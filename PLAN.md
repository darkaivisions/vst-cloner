# Plan: VST-Cloner (making effect plugins usable on Linux)

As of: 16 Nov 2026 (revised: original plan compared with what has been achieved)

## Goal
Use bought Windows effect plugins on Linux:
1. First check whether the original runs via **yabridge + Wine** (best solution, 100 % sound fidelity).
2. If not (iLok/PACE, crashes, CPU, GUI): measure the plugin by **black-box capture**,
   save it as an open profile (`.vcprofile`) and build a **free clone** (LV2/VST3/CLAP) from it.

Private use. No rewriting of decompiled code, no extraction of samples/assets.

## Principles
- **Black box first:** the clone is based on measured sound behaviour, not on code.
- **Clean-room separation:** REA provides only metadata/a functional specification (text, no code).
  The code-generating agent never gets decompiled code in its context (enforced technically).
- **Profiles are reusable:** capture once, rebuild as often as you like.
- **Platforms:** capture on Windows (licence/copy protection work natively) or on Linux via yabridge.
  Analysis, clone building and use on Linux (Windows supported as well).
- **Every clone is measured:** the finished clone goes through the same measurements as the original;
  part of the measurements (random combinations) serves only as a cross-check and is never used for fitting.

## Workflow
```
Windows PC (plugin licensed)           Linux PC
┌─────────────────────────┐  .vcprofile ┌───────────────────────────┐
│ Capture host            │ ──────────► │ App: analysis + clone     │
│ measures plugin offline │             │ build (VST3/LV2),         │
└─────────────────────────┘             │ comparison with the       │
                                         │ measurements              │
                                         └───────────────────────────┘
```

## Architecture
```
┌──────────── UI: Tauri v2 (Rust + web) ─────────────┐
│ Choose plugin → measure → clone · library · AI     │
└──────────────────────┬─────────────────────────────┘
                       │ JSON lines (jobs, progress, cancel)
┌──────────────────────▼─────────────────────────────┐
│ bridge (Node/TS)                                   │
├────────────┬───────────────────────┬───────────────┤
│ capture    │ clone                 │ agent         │
│ plan,      │ path A: fit + fixed   │ LLM providers,│
│ profile    │         C++ engine    │ roles         │
│            │ path B: builder agent │ (for path B)  │
│            │         + Faust (M7)  │               │
└─────┬──────┴──────────┬────────────┴───────────────┘
      │ stdio/JSON      │ CMake
┌─────▼──────────┐ ┌────▼─────────────────────────┐
│ vch-host,      │ │ plugin-template/<class>      │
│ vch-gui        │ │ C++/JUCE engine + model as   │
│ C++ / JUCE 9   │ │ data → VST3 + LV2            │
└────────────────┘ └──────────────────────────────┘
```

### Two paths to a clone
- **Path A – fixed engines (built):** for every effect class there is a parametric model, a
  deterministic fit in TypeScript (worker threads) and a C++/JUCE engine that computes sample-exactly like the
  TypeScript reference and receives the model as a data file. Fast (seconds to a few minutes),
  without an LLM, reproducible. Covers EQ, dynamics, distortion, delay and reverb.
- **Path B – universal clone (built, milestone 7):** for every plugin, whatever it is: a recurrent network
  conditioned on all controls (LSTM + FiLM) is trained with PyTorch on the GPU from measurements in which all
  controls are set at random, and runs in a C++ template that matches the PyTorch model exactly. Covers what no
  fixed engine covers – plugins without a class, multiband compressors, dynamic EQs, filters, bitcrushers,
  multi-effects – and is the fallback when path A only delivers "inaccurate".
- **Path C – builder agent (later):** an agent writes Faust code from `spec.md` and the measurements and
  improves it in a loop – readable, editable DSP where a network is not wanted.

### Components
- **UI:** Tauri v2 (`apps/desktop`): clone, library, AI models, live log.
- **bridge:** JSON-lines interface between the UI and the packages (jobs with progress/cancel).
- **vch-host / vch-gui:** C++20 with JUCE 9. Deliberately "dumb": loads a plugin, reads parameters, renders
  WAV input → WAV output per parameter set; `vch-gui` opens editors invisibly (Xvfb) and takes screenshots.
- **capture (Node/TS):** test signals (deterministic), measurement plan, driving vch-host, profile, CLI `vch`,
  plugin scanner.
- **clone (Node/TS):** measurement plans, fits, comparison and code generators per class (`eq/`, `dynamics/`,
  `distortion/`, `delay/`, `reverb/`), editor analysis (`gui/`), classification and batch run.
- **plugin-template:** C++/JUCE engines per class, shared parameter logic and clone editor in `common/`.
- **agent (Node/TS):** Vercel AI SDK for all LLM providers, later an MCP client for REA.
  Two separate roles: `analyst` (may use REA, produces `spec.md`) and
  `builder` (sees only `spec.md`, parameters, captures, metrics). So far only the setup, not yet part of the
  clone pipeline.
- **dsp/:** Faust templates (path B) and NAM training (milestone 5c) – still empty.
- TypeScript runs without a build step directly with Node ≥ 22.18 (type stripping).

## LLM integration
- Providers: OpenAI, Anthropic, Google Gemini, Mistral, OpenRouter (cloud);
  Ollama, LM Studio, llama.cpp server, vLLM (local, OpenAI-compatible, auto-discovery).
- Model choice per role (e.g. analysis locally, code generation in the cloud).
- Capability test during setup: tool calling, context length, structured output.
- Token/cost display per job, API keys in the OS keychain (libsecret / Windows Credential Manager).
- REA bundled as a pinned version, update check via `rea update` (REA needs Node ≥ 22.23.4).

## Effect classes and methods
Classification by rules (`classifyPlugin`: parameter names, category, name), one place for the app and batch.
Instruments, multiband compressors and dynamic EQs deliberately get no class. Where the rules find
nothing, the LLM will decide later (milestone 7).

| Class | Measurement | Model (path A) | Status |
|---|---|---|---|
| EQ / filter | impulse response per band group and filter shape × frequency × gain × Q, plus several bands at once | biquad chain, elliptic brickwall slopes, fitted Q curve; bands with a fixed shape and sliders of graphic EQs: shape, frequency, Q and gain scale from the measurement | ✔ – open: linear phase |
| Compressor / limiter | level staircase, bursts, long pauses, 100 Hz steps, noise | detector (RMS/peak, FF/FB), curve with knee, attack/release, opto memory, saturation | ✔ |
| Gate / expander / ducker | like compressor | expander curve with range, inverted curve | ✔ |
| Distortion (pedals) | sine level staircases at several frequencies, noise, quiet sweep | Wiener-Hammerstein (pre-filter → clipping → post-filter) | ✔ – 73 plugins in the batch, 46 good or better |
| Amp / tape | noise + music over a parameter grid | NAM / RTNeural LSTM, parameter-conditioned | open (5c) |
| Delay / echo | impulse with long silence, noise burst | delay line with feedback, low-/high-pass in the loop and in the wet path | first version |
| Reverb | impulse and decay | FDN behind a pre-delay; level and decay time in three bands | first version |
| Modulation (chorus, flanger, phaser, tremolo) | long sweeps, LFO detection | – | open (6b) |
| everything else | universal plan: all controls at random, noise/sweeps/level steps/burst/impulse | path B: conditioned LSTM (FiLM), trained on the GPU | ✔ first version – GxBoss DS1 3.8 % error on unseen combinations, MaBitcrush 10 % → 1.6 % (quantiser path) |

- **Parameter grid:** single-parameter sweeps + random combinations as a cross-check; per control a table
  onto the model values (PCHIP), interactions (e.g. automatic make-up) as terms of their own.
- **Switches:** up to four positions get a model of their own, including its structure, when needed.
- **Working point probe:** the measurement plan looks for a setting in which the effect audibly works
  (compressor compresses, delay has an echo).
- **DAW compatibility:** the clone keeps parameter names and ranges (automation/projects carry over).

## Agent loop (builder, path B)
1. Generate Faust code (or a model config) from `spec.md` + measurements
2. Compile (errors go back to the agent)
3. Render with identical test signals
4. Metrics per parameter point: ESR, spectral distance (multi-resolution STFT), level/latency alignment;
   for plugins with a class also the metric of the class (as in path A, so that both paths are comparable)
5. Iterate until a threshold or the maximum number of iterations; quality report into the profile

Experience from milestone 3: Faust compiles slowly (≈ 11 s per EQ band). The loop therefore needs
small compilation units and a cache.

## Quality assurance
- **`vch batch --class <class>`** measures and clones every installed plugin of a class (currently 339 plugins,
  time limit 15 min per plugin, report `report.md`/`report.json`, resumes after a cancel). Serves as a
  regression test: every change to a fit or model is checked against the whole collection.
- **Metrics:** "clone vs. original" (all measurements) and "unseen combinations" (cross-check only).
  Rating in five levels from "excellent" to "inaccurate"; thresholds per class.
- Clones that output NaN or whose measurement does not show the effect at all ("no compression measured")
  are flagged instead of rated well.
- Tests first with free/open-source plugins, where the result can be checked.

State of the batch runs (16 Nov with the rebuilt host; delay 15 Nov):

| Class | Plugins | Result |
|---|---|---|
| Dynamics | 12 (9 compressors/limiters, 2 gates, 1 expander) | 0.34–3.62 dB (23 Nov); 3× excellent, 2× very good, 5× good, 1× usable (GxExpander 3.62 dB), 1× "no compression measured"; unseen combinations 0.43–10.2 dB |
| Delay | 12 | 3× very good (ZamDelay 1.43 dB, Gxdigital_delay 1.95/1.94 dB), 2× good (Tal-Dub-3 2.87 dB, GxEcho-Stereo 3.12 dB), 2× usable, 4× inaccurate, 1× "no echo measured"; unseen combinations 0.78–10.5 dB for seven plugins, otherwise 15–26 dB |
| Reverb | 19 | 1.48–6.97 dB; 5× very good, 7× good, 7× usable; unseen combinations 2–16 dB; 11 plugins not repeatable and measured in isolation (FdnReverb 13.0 → 4.08 dB, ZynReverb can now be measured) |
| Distortion | 73 (+4 failures: 3× crash while measuring, 1× clone does not load) | 0.06–18.4 dB (GxFuzzFaceFuller 13.95 after the fix, still 58.7 in the run of 16 Nov); 12× excellent, 20× very good, 14× good, 14× usable, 13× inaccurate; 17 plugins not repeatable and measured in isolation (dRowAudio Distortion 3.30 → 1.96); unseen combinations mostly close to the overall value, otherwise up to 28 dB |
| EQ | 5 (+1 failure: ZamEQ2 outputs only NaN in the capture host) | MultiEQ 0.04 dB (excellent), x42-eq 0.50 dB (very good, now with shelves and high/low-pass), ZamGEQ31 0.66 dB, GxBarkGraphicEQ 0.62 dB, GxGraphicEQ 0.83 dB (good); several bands at once 0.25–2.13 dB |

## Profile format `.vcprofile`
Details: [docs/profile-format.md](docs/profile-format.md). ZIP container, versioned JSON schema:
```
manifest.json        schema version, plugin info, capture settings, host/OS
parameters.json      parameters, ranges, defaults, value texts
test-signals.json    segments + seeds of the test signals (reproducible instead of stored) + SHA-256
captures.json        index: render ID → file, parameter values, latency, level
captures/*.wav       responses as WAV float32 (lossless, ZIP-compressed)
model/               model of the class (eq.json, …), gui.json; later Faust .dsp, .nam
report.json          quality metrics of the last build
spec.md              functional specification (no code)                (from M7)
checksums.sha256
```
- Import → rebuild of the clone without the original plugin.
- No binaries, samples or code of the original in the profile.

## Project structure (monorepo)
```
vst-cloner/
├─ apps/desktop/      Tauri v2 UI
├─ bridge/            JSON-lines interface UI ↔ packages
├─ host/              C++/JUCE vch-host and vch-gui (CMake, Win + Linux)
├─ capture/           Node/TS: test signals, measurement plan, plugin scanner, CLI `vch`
├─ profile/           JSON schema + reader/writer + WAV I/O (TS)
├─ clone/             Node/TS: fits, models, comparison, editor analysis, batch
├─ plugin-template/   C++/JUCE engines: eq, dynamics, distortion, delay, reverb, common
├─ agent/             Node/TS: AI SDK, roles; MCP→REA, analyst/builder agent (M7)
├─ dsp/               Faust templates, NAM training (M5c, M7)
└─ docs/
```

## Milestones
1. **Profile format + capture host** ✔
2. **LLM layer** ✔ – providers, auto-discovery, capability test, keychain, costs, roles; CLI `vch llm …`
3. **EQ/filter** ✔ – Pro-Q 3: 0.10 dB over 149 settings
   - Open: linear-phase mode
4. **Desktop UI** ✔ – clone, library, AI models, log; modes EQ, dynamics, distortion, delay, reverb, general
   - Measurement displays ✔ – preliminary steps in the progress bar (repeatability, working point, switch search), notes
     "not repeatable" and "detected as switches", EQ badge for graphic EQs/fixed shapes/band groups,
     result line "several bands at once"; checked in the window with ZamGEQ31 and Tal-Dub-3
   - Preliminary renders are counted; the delay hint names the switch search and "at least n settings" ✔
   - Links to folders and images work (hidden folders were refused by the opener scope), images open
     enlarged inside the app, "capture the editor again" and "fit the model again" as options; English UI ✔
   - Live view ✔ – a column beside the workflow shows the running job as it happens and keeps the last state:
     the original's editor following every measured setting (opened a second time, invisibly; `vch-gui` takes
     further steps on stdin with `follow`, only the newest waiting one – no slower measuring: ZamComp 14 vs. 15 s),
     the controls of that setting, level over time and – per class – frequency response (EQ), transfer curve
     (dynamics) or spectrum of every render; while verifying the clone's render over the original's and the
     deviation per setting; the network's training error and validation; the rebuilt editor of the clone and,
     when comparing, the clone's own editor. Every vch-host render reaches the bridge through `hostRenders`,
     training and editor through `liveEvents`; at most four renders per second are summarised
   - **4b Editor reconstruction** (in progress) – wiggle test, OCR, needles, level bars, switch detection;
     74–82 % structural, 95–98 % colour similarity on four plugins
     - Knobs ✔ – rim and coloured outline, tick marks on mixed backgrounds, centre cap, direction of travel
       (anticlockwise, full turns), value arcs starting from a centre position
     - Bench ✔ – `vch gui-bench`: saved probes of 10 compressor/limiter/gate editors with hand-made labels, scored
       per element type; displays 19 % → 97 % right (0 extra), controls 84 % right
     - Meters ✔ – the editor is filmed while a sine rises from digital silence (and again with every threshold
       turned down): bars and LED chains in any direction, input or gain reduction, needles, LED rows a control
       switches; analyzers and time graphs (they keep moving at a held level), transfer curves (bent by
       threshold/ratio/knee)
     - App ✔ – replay of the recognition in the library details (controls moved, meter films, recognised
       elements over them) and a live preview while the original's editor is captured
     - Clone editor ✔ – level bars and LED chains in any direction (input, output, gain reduction), LEDs at the
       levels they light up at in the original's film (ZamComp: 40, 30, 20, 15 … at −39, −29, −18, −14 dB) and
       falling as fast; the transfer curve live from the clone's own curve, with the original's fill and a dot at
       the current level; analyzers/time graphs as a running history of level and gain reduction. Checked by
       filming the clone's editor like the original's (ZamComp, OmniCompressor)
     - Sweep over all installed effects (24 Nov, 270 plugins: probe, analysis, the rebuilt editor drawn next to the
       original): 196 with at least 80 % of the moving controls found; 31 without an editor of their own (LV2
       without UI, Calf's GTK UIs, Zyn LV2, Ma* VST3) and ~10 empty windows; AIDA-X's VST3 editor stays 10×10
       (its LV2 one opens). Without an editor the whole clone used to fail – now the clone gets an editor of its
       own (all its controls in a grid: knobs with name and value, switches, selectors), also delay and reverb
       clones that never rebuilt one
     - Bench scores the look as well (SSIM and colour of the rebuilt editor drawn from its SVG): 59 → 63 %.
       EQ band controls are controls (ZamEQ2's whole LMF band was missing), the EQ display is what several band
       controls change; values written on knobs with the original's decimals, coloured knob rings, fader tracks
       as lines with round thumbs, rows of scale numbers read and placed number by number, no labels invented
       from bevels or logo badges
     - Open: tick marks and scale ends of Zam knobs, logos, the EQ display draws a grid the original lacks;
       meter scales and labels inside displays; controls (45 extra detections, mostly LSP buttons);
       gain reduction of LSP Gate; XY points, knobs with a gradient and a small pointer (DS1), meter scales, font
       weights within a title, logos, frames/decoration; more editors in the bench
5. **Dynamics + distortion**
   - **5a Dynamics** ✔ – compressor, limiter, gate, expander, ducker; working point probe, interactions,
     models per switch position
     - Threshold below the test signal ✔ – compressors measured from −96 dB (GxCompressor unseen 7.79 → 5.50 dB)
     - Open: fit time (1–4 min per plugin), unseen combinations of GxCompressor (5.5 dB), DirectionalCompressor
       (9.6 dB) and GxExpander (10.2 dB)
   - **5b Distortion (pedals)** ✔ – Wiener-Hammerstein; GxBoss DS1: fundamental 0.68 dB, harmonics 1.8 dB
     - Detection sharpened (97 → 77 hits: a gain control alone is no longer enough); batch over 77 plugins:
       73 cloned, 46 good or better
     - Silent default setting ✔ – the measurement plan looks for a working point (turn up the drive control) when
       nothing comes out at the default setting; silent control positions are modelled as "off"; the capture
       extends the pre-roll when the plugin still settles after loading (switch-on click, all classes);
       GxFuzzFaceFuller 58.7 → 13.95
     - Open: gate behaviour of fuzz pedals (GxFuzzFaceFuller does not let quiet signals through);
       fuzz pedals with fundamental errors above 10 dB (GxAxisFace, GxFuzzFaceFuller, GxSunFace, Hip2B),
       bitcrushers (Bitta, MaBitcrush – need another model), crashes while measuring (GxAmplifier-X,
       GxCabinet), time-domain term in the fit
   - **5c Amps with NAM** – local training (CPU/GPU), Swanky Amp, TONE3000
6. **Delay + reverb + modulation**
   - **6a Delay + reverb** ← in progress – first version in CLI, batch and app ✔
     - Delay combinations, first step ✔ – echo detection relative to the level and at the rise, time tables
       (points without a visible echo, controls linear in seconds or tempo), combination renders for the fit,
       sum rule for several time controls; ZamDelay 2.71 → 0.78 dB, GxDelay-Stereo 10.9 → 6.1 dB
     - Controls with many steps (0 … 127, Zyn plugins) are interpolated instead of being snapped to the nearest
       measured point like switches – all classes; ZynEcho 24.5 → 20.3 dB
     - Hidden switches ✔ – a preliminary scan (`survey`) finds selectors and buttons that the plugin reports as
       continuous controls; the first step of a selector ("off") gets a model of its own; Tal-Dub-3
       24.4 → 8.1 dB on unseen combinations
     - Repeatability ✔ – the capture checks per control whether the plugin keeps a state that is not a parameter
       value (buttons), and then loads a fresh instance for every render (`isolate` in the host, all classes)
     - Open for delays: modulation (LFO in GxEcho/GxDelay), filter slopes steeper than one pole
       (Gxdigital_delay), self-oscillation and resonant filters (Tal-Dub-3); outside the model: two
       lines with crosstalk (ZynEcho, "L/R Delay"), tape echo with several heads (GxEchoCat),
       tube saturation (GxTubeDelay), DualDelay
     - Open: editor for delay and reverb
     - EQ detection extended ✔ – band groups with their own shapes (MultiEQ), named bands with a fixed shape
       (lowshelf, highpass, L/H), sliders of graphic EQs, switches reported as continuous; spatial effects
       (DirectivityShaper) excluded; cross-check with several bands at once
     - Open for EQs: high/low-pass of x42-eq (1.7 dB – the shape depends on the frequency), 24 dB slopes of
       MultiEQ (0.3 dB), ZamEQ2 (NaN in the capture host), EQs with controls without a dB display (Luftikus, EQinox) and
       crossover EQs (3 Band EQ) get no class
   - **6b Modulation** ← in progress – chorus, flanger, vibrato as the delay engine with an LFO on the delay time
     (`--class modulation`): a train of clicks (one every 40 ms) traces the LFO; centre, depth, rate per setting,
     delays beyond the click spacing unfolded with the impulse response, the LFO's start (phase, lead before the
     pre-roll) across all renders, then calibrated by measuring the model like the original. GxChorus: 4.0 dB
     clone vs. original (15 before the calibration), single controls 2.8 dB; the comparison aligns the LFO phase.
     Open: very fast and deep settings (9 Hz, 25 ms) let the repeats overtake each other – the clicks cannot follow
     them; phaser (allpass chain) and tremolo (the network already reaches 1 %) are not covered
   - **Night of 20 Nov: core functions per class** (each step measured before and after with `vch batch`, kept only
     where nothing got worse; results in `.vch-work/night/`):
     - Tremolo and phaser engines ✔ – the LFO also moves the level and the corner of an allpass chain with feedback;
       tremolo read off the dry part of the clicks, phaser off the notches of each click's spectrum. GxTremolo
       0.52, GxSwitchedTremolo 1.17, dRowAudio Tremolo 2.27, ZynPhaser 4.52, GxPhaser 7.83 dB. The network was
       better on GxTremolo (0.10 vs 0.44 dB spectral) and much better on GxPhaser (0.30 vs 5.2 dB): tremolos and
       phasers stay universal by default and get the engine in "engine vs. network". Chorus/flanger batch unchanged
     - Stereo delays ✔ – a model of its own for the right channel (ping-pong, stereo LFOs), both channels verified:
       DualDelay 26.1 → 7.8, GxDelay-Stereo 12.4 → 4.3, GxEcho-Stereo 12.3 → 3.5, Tal-Dub-3 8.5 → 2.9 dB,
       GxChorus-Stereo 7.5 → 3.7 dB; nothing worse
     - Reverb width ✔ – the clone's tails correlate as the original's (mono originals stay mono): width deviation
       MaFreeverb 42.8 → 0.0, GxReverb 33.2 → 1.1, Gxroom_simulator 32.2 → 0.0, MDA Ambience 10.5 → 1.6 dB
     - Dynamics: not changed. The batch (0.36–3.62 dB) is weak on unseen combinations (GxExpander 10.2,
       DirectionalCompressor 9.7, GxCompressor 7.7 dB); the worst combinations all have a long attack and a long
       release together. Limiting each control's sweep to the values it stands for helped by tenths only (and made
       single controls worse) – reverted. Checked on 23 Nov: an attack × release grid (3×3 renders, a correction
       table in the engine) was kept for no compressor – the tables already explain the grid. The worst
       GxCompressor combinations are a low threshold instead: the whole test signal lies above it, threshold and
       makeup cannot be told apart in the sweep (only threshold·(1−1/ratio)+makeup is measured), and the split
       chosen is wrong at another ratio (threshold + makeup refitted: 15.3 → 0.9 dB). Preferring "the control's own
       values" as a tie-break made darc and dpl worse (2.12 → 2.61, 0.36 → 0.68 dB) – reverted.
     - Dynamics ✔ (23 Nov): compressors get a test staircase from −96 dB instead of −60 dB, so a low threshold
       lies inside the signal and threshold and makeup separate. Unseen combinations GxCompressor 7.79 → 5.50,
       x42-comp 2.12 → 1.92, dpl 0.36 → 0.31, OmniCompressor 1.39 → 1.33 dB; ZamComp 1.02 → 1.22 (in the run-to-run
       spread: GxExpander moved 9.92 → 10.23 with an unchanged signal). Gates and expanders keep the −60 dB
       staircase (preset `gate`): with the quiet steps they got worse (GxExpander 9.9 → 11.3 dB). Also tried:
       fitting the quiet windows too (noise floor as limit) – worse for all, reverted
     - ZynChorus 16.98 → 2.89 dB with the tremolo/phaser commit: the capture is repeatable (two runs, 2.89 dB
       each) and the earlier capture refitted with the new code gives 2.89 dB too – the change is in the fit
       (which line exactly is not pinned down)
     - Editor (23 Nov): controls recognised 84 → 96 % (bench), scale numbers on curves and graphs (read from the
       original where tesseract manages – only LSP's time axis so far – else the clone's own)
     - GxPhaser: a wider search (16 stages, corners to 20 kHz) made it worse (7.8 → 18.1 dB) – the network stays
     - Ducking delays ✔ (23 Nov) – signal `duck`: impulse at −40 dB (does not trigger), then a probe tone at
       −80 dB through the delay with bursts at rising levels (6 dB apart) and a loud impulse; the probe's echo is
       the echo's gain over time. Model: peak detector (release), one-pole (attack), threshold, gain glide (0.1 s
       for Guitarix), wet path only. Fit per render with a grid (attack and release trade places on an impulse),
       start values kept where they explain a render nearly as well, a table keeps only the detector values its
       control clearly moves; working point probe (AMOUNT 0.5/56 does not duck); fresh instance per render (the
       duck signal reached into the next render). Batch: Gxduck_delay 6.84 → 1.01 dB (unseen 15.5 → 1.2),
       Gxduck_delay_st 10.20 → 4.60 dB (unseen 17.9 → 5.3); on the old captures (impulse at −6 dB, never seen)
       15.5 → 2.1 and 17.9 → 8.2 dB unseen. Other delays unchanged
     - Open: GxPhaser topology (the allpass model misses it); Gxduck_delay_st's echo itself (EFFECT/COLORATION)
7. **Universal clone (path B)** ← in progress – first version in CLI and app ✔
   - Capture plan `neural`, training (`dsp/neural/train.py`, PyTorch, CUDA), C++ template with the same network
     (~5 % of a core per channel), sample-rate adapter (other host rates, anti-alias filters, latency reported),
     verification by error-to-signal ratio, training environment set up from the app or `vch neural-setup`
   - Training recipe found by ablation on GxBoss DS1: 64 units, FiLM conditioning (validation error 0.16 instead of 0.30
     without), ESR normalised per render, no log-spectral loss term (it made training diverge), dry path
     initialised to pass the input; a plan with all controls at random cut the error on unseen combinations
     from 16 % to 3.8 %
   - Level on a logarithmic scale ✔ – the knobs set a gain exp(level) on the whole output (±104 dB), so volume
     controls spanning 100 dB and more can be learned; 50 random settings per control (128–400) instead of 12, 32 for
     the cross-check; errors measured against at least −60 dBFS (a turned-down setting no longer dominates the mean).
     Batch over five plugins, clone vs. original, all / unseen combinations (before → after):
     3BandEQ 2.5 → 0.56 % / 4.5 → 1.9 %, wolf-shaper 16.2 → 0.62 % / 3.7 → 4.2 %, gxtape 24 → 10.5 % / 124 → 14 %,
     ZamComp 81 → 21 % / 164 → 24 %, Tal-Filter-2 711 → 29 % / 92 → 70 %
   - Hidden switches ✔ – the survey (33 values per continuous control) finds selectors; the network sees the
     middle of a position in training and in the clone (Tal-Filter-2: filter type with 10 positions)
   - Training time: ZamComp 17 % after 6 min, 4.1 % after 20 (unseen 20 → 6.9 %) – 20 minutes by default
   - Captures 24-bit scaled to their peak (`scale` in captures.json): profiles about 40 % smaller
   - Transport in the capture host (optional per job: tempo, playing) ✔ – not used by captures yet; tempo-synced
     clones would have to read the host tempo themselves
   - Broad batch over 16 plugins (6 min each, clone vs. original, all / unseen combinations):
     very good: ZamAutoSat 0.00 % (no controls), gxts9 0.67 / 0.71 %, gx_tremolo 1.0 / 0.56 %, ZaMaximX2 1.8 / 2.2 %;
     usable: cheapdist 8.1 / 7.9 %, gx_bossds1 8.2 / 7.0 %, gxtilttone 9.7 / 10.8 %, gx_phaser 14.5 / 15.5 %;
     inaccurate: ZamGate 18 / 21 %, gx_chorus 19 / 19 %, ZynDistortion 20 / 22 %, ZamGEQ31 28 / 31 % (24 controls),
     gx_compressor 33 / 37 %, ZamDelay 40 / 38 % (long delay), MVerb 42 / 36 % (reverb tail), SwankyAmp 64 / 70 %
     (22 controls). Unseen ≈ training everywhere: the limit is capacity and training time, not overfitting.
     A plugin without controls failed to build (empty C++ array) – fixed
   - Tal-Filter-2 with the 24-bit capture and its 10 filter types: 89 / 84 %; the mean is set by a few settings with high
     resonance and the output turned down (one at 1077 %), the median render is at 22 %. Without snapping just as bad,
     so not caused by the positions; self-oscillation is hardly predictable sample by sample
   - Verdict by the typical setting (median) ✔ – mean and number of settings off by half the signal or more are
     reported next to it
   - 20 instead of 6 minutes for the inaccurate ones (typical setting / mean / unseen): ZynDistortion 2.2 / 16 / 22 %,
     ZamGate 4.2 / 17 / 20 %, ZamGEQ31 14 / 14 / 16 % (was 28 % mean), SwankyAmp 25 / 29 / 58 % (was 64 %),
     gx_compressor 24 / 28 / 32 %, gx_chorus 18 / 19 / 19 %, ZamDelay 33 / 40 / 38 %, MVerb 30 / 41 / 38 % – modulation,
     long delays and reverb tails do not gain from more time
   - Many controls, 20 min each (training / unseen): SwankyAmp 400 settings 64 units 27 / 58 %, 800 settings 27 / 46 %,
     128 units 67 / 70 % (800: 52 / 58 %); ZamGEQ31 15 / 17 %, 800 settings 15 / 16 %, 128 units 28 / 31 %. So up to
     800 settings (50 per control), the network stays at 64 units
   - Training no longer aborts on divergence: a batch with a non-finite gradient is skipped (ZamGate, gx_compressor
     had failed after 8 resets), and should it still keep diverging the best state so far is kept
   - Outliers of the typical-good clones share a cause: ZynDistortion at high drive + level + little high-pass (hard,
     loud clipping), ZamGate in "shut" mode with deep attenuation (hard switching). Drawing such settings more
     often in training (--focus 0.5) made both worse (median 2.2 → 4.2 %, 4.2 → 7.9 %) – removed again
   - Class engine or network ✔ – `vch compare` renders several clones with the settings of one profile and measures
     them alike, `vch best` clones a plugin both ways and keeps the better. The measure is the spectral deviation
     (third-octave levels in 85 ms frames, phase-blind, 40 dB floor: gxts9 at 0.65 % ESR shows 0.9 dB); the ESR
     prefers a network that leaves out the echoes. ZamDelay: delay engine 6.6 dB vs. network 13.2 dB, MVerb:
     reverb engine 3.3 vs. 9.7 dB, GxChorus: modulation engine 1.8 vs. 2.2 dB
   - Echo path ✔ (25 Nov) – long delays the LSTM cannot remember: the impulse response of every render (deconvolution,
     the input is known) gives the echo time; a robust additive model (a curve per control, on the sample or log scale)
     explains it from the knobs and leaves out renders it does not fit (ZamDelay: 289 of 401, the rest wrap their buffer
     above ~5.5 s; median 0.4 samples off). Where it explains at least a fifth of the renders, the network gets a
     feedback delay W = Hin·D·X / (1 − g·Hloop·D) – time from that model, wet, feedback and two biquads from FiLM –
     computed over the whole render in the frequency domain in training (4-point Lagrange delay, as in the clone),
     an extra LSTM input and added to the output; the clone runs the same recursion. ZamDelay, same 433 settings,
     typical / mean: spectrum 6.75 / 6.17 → 5.09 / 5.23 dB, error 32.9 / 40.3 → 18.5 / 30.9 % (6 instead of 20 min of
     training; delay engine 3.41 / 4.80 dB). No echo path found for gxts9, gx_compressor, ZamGate, gx_tremolo,
     gx_chorus, MVerb. Even fitted to a single setting the structure leaves 17–27 % on the worst ZamDelay settings,
     spread over the whole render (dry path included) – the rest is not the echo time
   - Tail path ✔ (25 Nov) – reverb tails: where the impulse responses keep a decay after 100 ms that lies 10 dB above
     the same span before the impulse (a distortion's or compressor's unexplained part spreads over both: gxts9,
     gx_compressor, ZamGate, gx_tremolo, gx_chorus 0 %, MVerb 82 % of the renders), the network gets a tail: the input
     convolved with decaying octave-band noise (6 s, each channel its own noise), level and decay per band and the
     predelay from FiLM. The LSTM keeps learning sample by sample; the tail learns from a phase-blind loss on
     third-octave levels of LSTM + tail (as spectralDeviationDb), and the best state is chosen by that. The clone
     convolves without latency (direct FIR for the first 512 samples, overlap-save partitions after), rebuilds the
     impulse on a thread when the knobs move and refuses one ordered before a reset (the host's last block before a
     reset moves the knobs part of the way: 4.48 instead of 3.00 dB). ~2.5 % of a core for stereo. Such clones are
     judged by the spectral deviation (spectralVerdict). MVerb, same 433 settings, typical / mean: network 5.31 /
     5.56 → 2.83 / 3.00 dB (6 min), reverb engine 2.51 / 2.81 dB
   - Broad batch over 16 plugins after echo + tail path (6 min each, clone vs. original, typical / mean; nbatch3
     before): gxts9 0.18 / 0.18 % (0.67), gx_tremolo 0.06 / 1.0 %, ZaMaximX2 1.1 / 2.4 %, cheapdist 1.7 / 2.1 % (8.1),
     gx_bossds1 3.8 / 3.9 %, gxtilttone 6.1 / 6.4 % (9.7), gx_phaser 0.56 / 14.6 %, ZynDistortion 2.3 / 23 %,
     ZamGate 10 / 43 % (18; validation the same with the code before the echo path, 0.21 / 0.25 both – training noise),
     gx_chorus 18 / 19 %, gx_compressor 22 / 32 % (33), ZamGEQ31 28 / 29 %, SwankyAmp 58 / 59 % (64); ZamDelay 18 / 31 %
     (40), spectrum 4.96 / 5.09 dB; MVerb 2.82 / 2.99 dB (spectrum; network before 9.7 dB). Found on the way:
     ZamGEQ31 got an echo path – the ringing of its 32 Hz band peaks 20–40 ms after the impulse; an echo must now stand
     3× above the impulse response 2–10 ms either side (ZamDelay ≥ 8× in 99 % of its renders, the EQ ≤ 0.7×).
     cheapdist trained nothing after step 1000: every gradient was non-finite and skipped without end – 50 in a row
     now count as a divergence (2.1 instead of 13 %). A clone with a tail reports the sound in every line (mean,
     unseen combinations, largest deviations) instead of the error sample by sample
   - Quiet settings of a reverb clone ✔ – MVerb with its gain at 0 (original −82 dBFS) gave a tail at −36 dBFS: the
     band gains are on a log scale (silence only at −∞) and the tail got too little of the clipped gradient beside
     the large sample error. The tail now has a linear amount (a film() row, 1 at the start; `tail.amount` in the
     model, older models without) and the phase-blind loss weighs 0.5 instead of 0.05. The spectral deviation also has
     the error ratio's silence floor (bands below a −60 dBFS signal − 40 dB count as silence). MVerb clone, typical /
     mean / unseen: 2.82 / 2.99 / 3.02 → 2.67 / 2.74 / 2.93 dB (reverb engine 2.51 / 2.81); gain at 0 still the
     largest deviation (23 instead of 39 dB)
   - Echo and tail together ✔ – the tail path no longer waits for the echo path to be absent: a delay's echoes alone
     rarely pass the tail check (ZamDelay: 10 of 67 sampled renders, a fifth needed), a delay into a reverb does. The
     tail keeps its own spectrum of the input (a longer FFT than the echo path's). Synthetic test (no installed plugin
     has both; vch-host renders one plugin): ZamDelay's renders into a reverb whose decay its LPF sets, 6 min, unseen
     combinations: echo path alone 5.49 dB, echo + tail 4.36 dB; the clone built from it 4.35 dB (C++ = Python)
   - Stereo verification ✔ – the clone plays as many channels as the original was captured with and each channel is
     compared with its own; a new measure compares the side signal (L − R)/2, its floor 40 dB below the original's
     mid signal, and says whether the clone is wider or narrower. MVerb: its tail is decorrelated (L/R correlation
     around 0 per octave), like the clone's noise of its own per channel – stereo image 4.21 dB typical, on average
     as wide as the original (side signal while the music plays: −0.4 dB); sound per channel 2.88 dB. Found on the
     way: the network leaves a DC offset of about −58 dBFS where the original is silent
   - DC blocker ✔ – a high-pass at 0.25 Hz on the clone's output: MVerb's DC where the original is silent −58 → −153
     dBFS, nothing else moved (MVerb 2.88 dB, gxts9 0.18 %); at 1 Hz the phase shift below 20 Hz, where the test
     signal holds 0.6 % of gxts9's energy, raised its error to 0.22 %
   - More controls ✔ – the network follows up to 32 (was 24): ZamGEQ31 with all 30 bands 27.9 % typical, unseen
     29.6 % (with 24 bands and six left at 0 dB: 28 / 34 %). A plugin with more: the survey sets every control to a
     few values besides and keeps the 32 that move the sound most from the initial state; the capture says which stay
     at their initial value. A control that sets the channels against each other (side stronger than mid with the
     same signal on both, master_me's phase L/R) is left out for every plugin: one network serves both channels, and
     with phase L half the renders were 100 % off. Profiles whose renders are partly mono, partly stereo train now
     (each padded to the widest). master_me (54 controls, a mastering chain): 32 kept – the left-out ones barely act
     from the initial state (gate times with the gate open, side EQ with L = R); the clone is far off (typical 55 %)
     because the leveler acts over seconds (up to ±60 dB): training windows reach a loss of 0.04–0.26, whole renders
     50 % (two seeds), and training on whole renders (stream mode) does no better (55 %). Its state outlives a reset
     (the same setting 40–48 % apart after another one); the repeatability check caught it, every render had a fresh
     instance
   - Level history ✔ – the network trains on windows of 0.1 s and an LSTM forgets within tens of milliseconds, so a
     compressor's release (up to seconds) was out of its reach. It now also hears the input level as six followers
     with fixed time constants (`dsp/neural/envelope.py`, the same in NeuralEngine.h in double precision): three peak
     followers in dB with an instant attack falling 20 dB in 0.05 / 0.4 / 3 s, three power followers of 5 / 50 /
     500 ms; the knobs pick and blend what their attack and release need. They depend on the input alone (one array
     for all renders, computed once), cost about nothing in training (19 500 instead of 20 000 steps in 6 min) and
     are on for every plugin. Same capture, 6 min, typical / mean cross-check (without → with): gx_compressor 24.6 /
     35.6 → 3.0 / 5.3 %, ZamComp 7.5 / 13.0 → 4.0 / 8.4 %, ZamGate 3.2 / 13.7 → 1.5 / 10.2 %; no harm where nothing
     is dynamic (gxts9 0.41 → 0.33 %, 3BandEQ 0.71 / 2.0 → 0.53 / 1.65 %). The gx_compressor clone built from it
     (C++): typical 1.11 %, mean 1.91 %, unseen 4.25 % (before: 24 / 28 / 32 % after 20 min). Stored models are
     trained again (revision 2). ZamGate's worst settings all have mode open/shut = 1 (up to 74 %)
   - master_me with the level history: no better (typical 72.7 → 75.8 %, mean 56.0 → 54.9 %). The cause is not its
     leveler: 325 of 833 renders are exactly silent and 80 more below −60 dBFS – a low input gain with a high gate
     threshold shuts the gate. The network then turns quiet everywhere: on the audible cross-check renders it is
     5–49 dB too quiet, nearly constant over the render (97 % typical). Trained without the silent renders: 40 %
     typical on the audible ones (and still quiet, −66 dBFS typical, where the original is silent). A damped loss per
     render (log(1 + ESR): 93 %; ESR/(1 + ESR): 94 %) does not help – reverted
   - Silent settings measured again ✔ – a random setting whose output peak stays below −60 dBFS gets a new one from
     the planner (`replace`, a seed of its own per round and purpose; id, purpose and label stay) and only those are
     rendered again, up to 4 rounds; the first tenth of each purpose's random settings may stay silent, so the clone
     still learns to shut. Only the universal plan uses it (the class plans move one control at a time, a silent
     setting is a measurement there). master_me: 270 → 129 → 67 → 24 replaced, 84 kept; capture 18 → 22 min, profile
     500 → 747 MiB (silence packs small). 6 min, with level history: cross-check typical / mean 76 / 55 → 27 / 32 %,
     audible renders 97 / 92 → 31 / 36 %; where the original is silent the clone stays at −79 dBFS (typical)
   - ZamGate's mode open/shut = 1: an inverted gate – it shuts while the level is above the threshold, after its
     attack. Mode 0: 170 renders, 3 above 20 %; mode 1: 213 renders, 46 above 20 % (with the level history). The error
     is the gain over time (a gain per 50 ms block leaves 0.07–0.23 of 0.74–0.88), not clicks: with a high makeup a
     quiet passage leaves the gate open at +27 dB, and a loud entry then passes for the attack time at up to +13 dBFS
     before it shuts – the clone already gives −16 dB there. The network would have to count how long the level has
     been above a threshold that a knob sets; rise-limited followers (5 ms power, up 20 dB in 0.05 / 0.4 / 3 s, fall at
     once) did not help (46 → 51 above 20 %) – reverted. Would need a gate path whose threshold, attack and release
     film() sets (a sequential detector per render: slow in training)
   - Broad batch after level history + silent settings measured again (same 16 plugins, fresh captures, 6 min each,
     C++ clone vs. original, typical / mean; batch after the echo + tail path before): gx_compressor 22 / 32 → 1.78 /
     2.44 %, ZamGate 10 / 43 → 3.7 / 16 %, gxtilttone 6.1 / 6.4 → 2.5 / 4.1 %, gx_bossds1 3.8 / 3.9 → 2.2 / 2.4 %,
     ZynDistortion 2.3 / 23 → 1.15 / 19 %, ZaMaximX2 1.1 / 2.4 → 0.86 / 0.81 %, ZamDelay 18 / 31 → 13 / 25 % (spectrum
     4.96 → 4.48 dB), SwankyAmp 58 / 59 → 53 / 54 %, MVerb 2.82 / 2.99 → 2.68 / 2.82 dB; unchanged within the spread:
     cheapdist 1.6 / 1.9 %, gx_phaser 0.49 / 14.7 %, gx_tremolo 0.09 / 1.1 %, gx_chorus 18 / 19 %, ZamGEQ31 30 / 31 %,
     gxts9 0.18 → 0.26 %, ZamAutoSat 0.01 %. Nothing got worse beyond run-to-run noise. The batch's ZamDelay took 12 h
     because the machine suspended overnight (verification itself 0.5 s per setting)
   - Chorus: not a bug – the network finds the dry signal plus an average and stays there (validation 0.1855 over the
     whole run); an LSTM cannot carry a delay of 5–25 ms moved by an LFO. Spectrally it is close to the modulation
     engine already (2.23 vs 1.84 dB). A modulated echo path would need the LFO's phase per render; GxChorus's deep
     settings smear the impulse response over 10–90 ms (deconvolved peaks below 0.03)
   - Open: Tal-Filter-2 (its modulation follows a drawn curve stored in the plugin state – flat in the
     initial state, not a parameter), ZamGate in mode open/shut = 1 (needs a gate path), wow/flutter/hiss of gxtape cannot match
     sample by sample
   - Modulation path ✔ (1 Dec) – chorus, flanger: the neural signal ends with a train of clicks (one every 20 ms for
     1.5 s); the times of their repeats, unwrapped from the first click's, trace the delay per render and channel, a
     sine or triangle fitted to them gives centre, depth, rate and phase (GxChorus: centre = delay/2, depth =
     depth·centre, rate = the Freq control to 0.001 Hz, LFO started 0.507 s before the input, right channel π/2 on).
     Curves over the knobs (echo.py's features plus the log of every control, smooth, only the controls that explain
     more settings – two at once where one alone explains none: a flanger's centre is depth + width) predict them.
     The clone adds x(t − d(t)) per channel with a wet level from film(), runs the LFO from its reset, and is
     verified with the capture's pre-roll (with 0.1 s the LFO was off: 1.71 instead of 0.94 dB). Sample-exact is out
     of reach for a deep chorus: ±27 ms is off by many samples once the rate is off by 1e-5 Hz (fitted to each whole
     render 3 %, from the knobs 16 %), so the wet level learns phase-blind and such clones are judged by their
     spectrum, as reverbs. C++ clone vs. original, typical / mean (unseen) – before: GxChorus 2.23 / 2.29 dB, stereo
     9.8 dB (the clone 8.7 dB narrower) → 0.94 / 1.29 (1.53) dB, stereo 2.3 dB, as wide as the original;
     gx_flanger: 2.20 dB unseen without the path → 0.58 / 0.84 (1.05) dB, error 21 → 9.7 %; drowaudio-flanger
     (triangle): 3.14 dB → 0.85 / 1.57 (1.90) dB. No path (correctly) for gx_phaser, gx_tremolo, gxts9, ZamDelay,
     MVerb, ZamGate. Feedback ✔ (1 Dec): drowaudio's worst settings all had Feedback ≥ 0.9 (median error 3 % below
     0.2, 50 % above 0.8) – the path gave only the first repeat, the flanger's resonance (repeats at 2d, 3d …) was
     missing. The gain from one repeat of a click to the next (sums around the repeats, 65th percentile over the
     clicks) follows Feedback to ±0.02; training sums Σ g^(k−1) x(t − D_k), the clone runs the recursion (0.04–0.4 dB
     apart: every pass interpolates once more). drowaudio-flanger 0.85 / 1.57 (1.90) → 0.29 / 0.67 (0.99) dB, worst
     8.9 → 7.0 dB; gx_flanger (feedback −0.77 … 0.89) 0.58 / 0.84 (1.05) → 0.51 / 0.70 (0.97) dB; GxChorus unchanged
     (no feedback found). Then (1 Dec): renders whose shape is not the plugin's measured again with it (a shallow
     triangle fits a sine as well: drowaudio's lowest Intensity was left out, the curve put its delay at 0 instead
     of 8 samples – random combination 7, 5.4 dB, gone); LFOs too slow for a period in the clicks (< ~1 Hz) measured
     with the curves' centre and depth (rate and phase from the stretch of the sweep); feedback up to 0.99 (the
     slowest, most resonant setting 6.4 → 4.4 dB); the percentile away from zero for a negative gain; and a product of
     two controls in the curves (gx_flanger's feedback is FEEDBACK times MIX in effect, its sign flips with MIX: 87 →
     152 of 282 renders explained). drowaudio-flanger 0.29 / 0.65 (0.81) dB, gx_flanger 0.47 / 0.68 (0.90) dB,
     GxChorus unchanged. Left: the worst settings at 4–4.7 dB, all with feedback near its limit. Not covered: ZynChorus (LFO shape and randomness are controls, delays beyond 18 ms move faster
     than the clicks can follow), gxtubevibrato (its delay moves in steps every 0.1 s), phasers
   - LFO path ✔ (1 Dec) – phasers: an allpass chain fitted to the clicks' answers did not explain gx_phaser (31–44 %
     left over with up to four second-order sections), and every phaser is built differently. Instead the LFO is read
     off the clicks – a scalar of every answer (its lag-1 correlation: where the notches stand; the ringing's energy;
     the click's own level for a tremolo) follows a sine, 95 % explained – its rate follows the knobs (the modulation
     path's curves), its phase one lead for all renders (0.507 s as GxChorus's). The LSTM hears sin θ and cos θ after
     the level followers and learns what the LFO does; the clone runs the LFO from its reset. gx_phaser: mean error
     14.9 → 3.95 %, unseen 15.7 → 3.2 %, settings off by half the signal or more 38 → 3 (C++ clone).
     Slow LFOs ✔ (3 Dec): the three left were mostly wet at < 1 Hz – measured well, but the rate curve left them out
     (±20 % over less than a period against a 0.5 % tolerance) and bent below them (−0.004 Hz for 0.62 Hz); a rate
     error that small still turns the phase half a period over the ~8 s from the reset to the clicks. Clicks 1.5 → 4 s
     (signal ~8.5 → 11 s; the echo path's FFT 2¹⁹ → 2²⁰, else the response wrapped round into an echo at the
     render's length), 30 % rate tolerance under 2 periods, the curve held at the slowest rate measured. gx_phaser:
     LFO in 150 of 151 renders (was 128), rates as the plugin shows them (0.625 for 0.6246 Hz), mean 3.95 → 2.11 %,
     unseen 3.22 → 2.70 %, none off by half (worst 13.6 %). Others: drowaudio-flanger 0.81 → 0.67 dB unseen,
     gx_flanger 0.90 → 0.90, GxChorus 1.54 → 1.53; ZamDelay's echo still found. Looked for only without a modulation path; no path
     (correctly) for gxts9, ZamDelay, MVerb, ZamGate, gxtubevibrato. Free LFOs ✔ (3 Dec): an LFO whose rate
     follows the controls but whose phase does not follow the reset runs freely – every render (validation too)
     gets the phase measured in it, moved to the curve's rate at the clicks' middle; the clone starts at the channels'
     offsets and is judged phase-blind. Both paths (modulation.free_phases). gx_tremolo: its LFO now also read off
     the level over the noise segments (2.7 ms windows, up to 150 Hz, relative to each segment's mean and at least a
     period per segment – else MaBitcrush's level-dependent gain looked like a 0.2 Hz LFO); its Reset control
     restarts the LFO with every host block (93.75 Hz = 48000/512), not followable. Network vs. original, training /
     unseen: gx_tremolo 1.15 / 0.67 → 0.73 / 0.24 % (clone 0.39 dB, as without); ZynPhaser 15.2 / 18.2 → 16.1 /
     18.5 % (its LFO in 186 of 651 renders, and a Randomness control – no gain); no LFO for balance, MaBitcrush,
     MVerb. ZynChorus still has no modulation path (99 / 79 of 501 renders: its feedback and L/R cross let the
     strongest repeat jump between echoes)
   - Channels ✔ (3 Dec): where the channels differ (side above −30 dB of the mid in a tenth of the renders, no tail)
     the network hears which channel it computes – every render trained as one per channel, the channel one more
     condition after the knobs; the clone computes the conditions per channel. The survey's "sets the channels
     against each other" no longer leaves a control out. PingPongPan (LFO path, channels π apart): mean 1.47 %,
     unseen 1.05 %, stereo image 1.1 dB. Not solved: x42 balance – per-channel delays up to 2000 samples (no echo path
     per channel) and, without them, signs that hang on channel × invert × assignment: the FiLM net averages them to
     silence (median error 0.91 with or without)
   - Tail width ✔ (3 Dec): a stereo tail's noise is cos φ · n₀ ± sin φ · n₁ per channel, φ one more film row
     (π/4: as before), learnt from the phase-blind loss on L − R. MVerb (6 min): sound 3.02 → 2.97 dB, unseen 3.27 →
     3.10, stereo image 4.49 → 4.36 dB – most of its stereo error lies elsewhere
   - Quantiser ✔ (3 Dec): an output on a grid Δ · (k + o) (few levels, spacings whole multiples of the smallest) –
     Δ a curve over the knobs, o one per channel; the output snapped to it straight through in training and in the
     clone, which then skips its DC blocker (MaBitcrush rounds down: +0.04 left, −0.08 right). MaBitcrush (now with
     its control – it was left out as setting the channels against each other): network 14.9 / 11.5 → 0.35 / 1.63 %,
     clone mean 0.60 %, unseen 1.63 %, typical 0.09 %
   - Linear path ✔ (4 Dec): where every output channel is the input at a few gains and delays (≤ 3 taps per channel to
     −30 dB in 95 % of the training renders) no network runs. Taps by matching pursuit on the output's correlation
     with the input; delays as curves over the knobs (a line where it does as well, fitted so it rounds to every tap –
     the plugin rounds), each a source; gains per channel and source as a sign per switch combination and log |g| as
     an additive model with products of two controls, chosen by cross-validation. LinearEngine.h: a delay line per
     input, the source's input the channel it feeds at the defaults. With it: clone parameter tables strictly
     monotonic (equal neighbours from rounded texts made the host read back another value – a delay a sample short).
     x42 balance: clone mean 164 → 0.45 %, unseen 103 → 0.78 %, typical 0.05 %; Calf Haas enhancer (3 taps: the input and a delay
     per side): network 89 % → clone mean 0.59 %, unseen 0.03 %. No false path for MaBitcrush, MVerb, PingPongPan, GxChorus, ZynEcho. Not solved: LSP delay
     compensator (its delay hangs on the mode – samples, distance or time – which additive curves cannot follow:
     delays need products with a switch too), balance with both delays equal (the capture feeds one signal to both
     inputs, so two paths with opposite signs merge into one gain that crosses zero; a stereo capture signal would
     tell the inputs apart – also needed for a swap of the channels)
   - Echo time per channel (4 Dec, untested on a plugin): where the channels' echoes are apart in 30 % of the renders
     and a curve per channel explains each, an echo time per channel (the channel as a condition). IEM DualDelay is
     no test (with two channels it runs Ambisonics: the right output is silent), ZynEcho's channels share their echo
   - Stereo test signal ✔ (4 Dec): the universal signal ends with 2 s of silence, then noise in the left input alone,
     1 s, noise in the right alone (segments with params.only; a mono capture keeps the left one, older profiles
     regenerate unchanged). The network trains on the part before (it hears one input per channel); verification
     and compare feed the clone every channel, so a network clone of a plugin that mixes the channels shows it there
     (PingPongPan unchanged: unseen 1.03 %). The linear path reads the whole capture: a tap is a pair of an input and
     a delay (matching pursuit over both inputs' correlations), a source is a delay curve from one input, its input
     measured – a swap of the channels, a mid/side matrix and two paths at one delay come apart. Gains only for the
     sources the search found in a channel (Calf's gains of 64³ left an unrouted input far above ZERO). Calf Haas
     enhancer from a stereo capture: clone mean 0.47 %, unseen 0.13 %, with its side path now measured; x42 balance
     0.47 % / 0.79 %, as from the mono capture. Captures of stereo plugins grow (outputs no longer stored mono)
   - Delay curves per switch position ✔ (4 Dec): where a switch picks the control that sets the delay, products of
     the switch with the controls (a line per position); a position without taps of the curve takes the delay an
     earlier curve has there (the sources then coincide and the clone sums their gains). A line takes no ridge
     (1e-6 pulled LSP's 10000-sample slope a sample off); the rounding steps keep the best curve on the way. LSP delay
     compensator: network 8.4 dB → linear clone typical 0.22 %, sound 0.98 dB, unseen 11.9 %; left: settings where
     dry and wet cancel (5000× of a near-silent output) and dry gains that ramping and the phase switches change in
     ways the log-additive model misses
   - Click train cut for training ✔ (4 Dec): without a modulation or LFO path the 4 s of clicks (a third of the
     signal) shrink to 0.5 s for training (gxtilttone 11.2 → 2.99 %); the echo path's deconvolution ignores the
     input's clicks (ZamGate's false echoes at 20/40/100 ms gone, ZamDelay keeps its curve). gx_compressor: the
     remaining error sits in the clicks part (~12 % against ~1.9 % before it) – 1.5 s of clicks kept (5 Dec) instead of 0.5 s: gx_compressor
     (two seeds) mean 8.9 / 7.4 → 7.0 / 6.3 %, unseen 19 / 14 → 11 / 10 %, sound 2.6 / 2.4 → 2.2 / 1.9 dB; gxtilttone
     typical 2.0 → 2.4 %, sound 1.24 → 1.11 dB. Unchanged with today's code (6 min): ZynChorus 2.94 dB (a tail path
     found, so no crosstalk path; stereo image 2.5 dB), SwankyAmp 59 %, ZamGEQ31 28 % (the EQ class clone: 0.66 dB)
   - Plugins with one input / one output ✔ (4 Dec): no stereo end for one input; verify and compare feed what the
     original heard and compare only the outputs it has (gx_compressor 19.8 → 3.9 %; ZamGate, whose sidechain JUCE
     counts as a second main input: typical 8.5 %, sound 2.3 dB)
   - Crosstalk ✔ (4 Dec, cross.py): where an output answers the other input at the signal's end (≥ 10 % of the
     renders), each channel's network trains on the whole signal and hears the other input as one more LSTM input
     with a dry gain of its own (FiLM row); not beside an echo, tail or modulation path. Validation's interval
     doubles while it takes more than a fifth of the time (whole renders one by one: Bandisto made 10500 instead of
     18500 steps). mda Bandisto (6 min): typical 19.3 → 18.2 %, sound 3.45 → 2.65 dB, stereo image 7.65 → 2.11 dB
     (at equal steps 16.7 %, 2.28 dB, 1.98 dB); RezFilter stays inaccurate (36 %), its stereo image 3.4 → 1.5 dB
   - Regression with today's code (5 Dec, 6 min, typical / unseen): gxts9 0.40 / 0.38 %, cheapdist 0.88 / 1.10 %,
     gx_bossds1 0.81 / 0.74 %, ZaMaximX2 0.70 / 1.02 %, gx_phaser 0.07 / 0.59 %, gx_tremolo 0.12 / 0.36 dB,
     drowaudio-flanger 0.26 / 0.67 dB, ZamDelay 12.3 / 17.4 %, MVerb 2.92 / 3.24 dB, mda Combo 19.4 / 37 %, mda Stereo
     21.7 / 29 % (an echo path found, so no crosstalk path) – the distortions better than before (more steps: the
     validation interval)
   - Signed gain as an LFO feature ✔ (5 Dec): the click itself with its sign – an auto-panner that rotates the signal
     (mda RoundPan: cos θ left, sin θ right) turns the sign, and its level, a rectified sine bent by the log, fitted
     nothing: the network learnt silence (99.7 %). RoundPan 99.7 → 1.71 % (unseen 6.6 %, stereo image 0.70 dB);
     PingPongPan takes it too (mean 1.68 → 0.86 %); gx_tremolo, gx_phaser unchanged. The level feature skips the noise
     of the stereo end (beyond the part the network trains on)
   - A weak echo path gives way to crosstalk ✔ (5 Dec): where the echo curve explains under half the training renders
     and an output answers the other input, the crosstalk path takes over (mda Stereo, a Haas delay between the
     channels: echo in 65 of 251 renders; typical 21.7 → 17.7 %, unseen 29 → 22 %, sound 3.21 → 1.45 dB, settings off by
     half 48 → 8). ZamDelay (395 of 401) keeps its echo path
   - AVX2 beyond Linux ✔ (4 Dec): MSVC on x64 compiles the network's step once more in NeuralStepAvx2.cpp with
     /arch:AVX2 and picks it from CPUID (OSXSAVE/XCR0 checked); other GCC/Clang (macOS on Intel) a target("avx2")
     copy with __builtin_cpu_supports; Linux keeps target_clones. The step body and its helpers are static, so the
     AVX2 unit exports stepAvx2 alone. Tested here with GCC through VCH_STEP_UNIT=ON: Bandisto clone bit-identical
     to the target_clones build; MSVC itself untested
   - The product's 20 minutes against the batches' 6 (5 Dec): the inaccurate ones mostly lacked steps – mda Bandisto
     typical 18.2 → 8.46 % (mean 12.6 %, sound 1.50 dB, stereo image 0.62 dB), mda Combo 19.4 → 3.67 % (mean 10.7 %,
     sound 1.51 dB); unseen combinations gain less (Bandisto 41 → 21 %, Combo 37 → 26 %). The regression's 6 minutes
     understate what the app (default 20) delivers. The rest at 20 min (typical, 6 → 20): SwankyAmp 59 → 26.8 %
     (unseen 48 %), ZamGate 8.5 → 7.4 %, ZamDelay 12.3 → 10.6 %, ZynChorus 2.94 → 2.25 dB (stereo image 1.63 dB);
     barely moved: mda Stereo 17.7 → 17.6 %, ZamGEQ31 28.2 → 25.2 %, mda RezFilter 36 % – there the method lacks
     something, not time
   - "Hung" host – not hung: the ZynChorus clone's verify (started 5 Dec 13:29) seemed to stand still for 41 h with
     3 min CPU, but the machine was suspended 13:31 → 6 Dec 17:54, awake 11 s, then suspended until 7 Dec 07:21 –
     about 3.5 min awake, matching the CPU time; the rerun's verify took 27 min (533 settings, ~3 s each). The
     watchdog (a host silent for 10 min is stopped, the neural verify measures once more) stays as a safeguard; Node's
     timers run on the monotonic clock, so a suspend does not trip it. Long batches: under
     `systemd-inhibit --what=sleep:idle`
   - Weight decay (--decay, AdamW; mda Combo, 20 min): 0.01 typical 3.67 → 3.27 %, unseen 26.4 → 21.9 %, mean
     10.7 → 11.5 % – within a seed's spread, not taken as default; 0.1 ruins it (19.6 %, unseen 36 %)
   - Open: ZynChorus; editor
     reconstruction is shared with the class clones
   - Later: builder agent (Faust loop, analyst agent with REA and `spec.md`, clean-room separation)
8. **yabridge check** ✔ – selecting a Windows plugin runs a second of audio through it via yabridge and says
   whether the original already works (first finding: Pro-Q 3 is silent since Wine 11.22)
9. **Distribution** ← in progress – AppImage ✔ (`npm run app:appimage`, runtime unpacked on first start; needs
   CMake and a C++ compiler on the system); Windows on GitHub Actions ✔ – tests, host (MSVC), a clone built and
   verified through vch-host end to end, NSIS installer with the runtime (58 MB). Not yet tried on a real Windows
   machine: installing, unpacking with directory junctions, a capture of a real plugin. Toolchain check ✔ – the
   app says which of CMake, compiler (Visual Studio via vswhere), Ninja, Xvfb, yabridge, Tesseract are missing
   and how to install them. Release workflow ✔ – a tag builds the Windows installer and the Linux AppImage and
   publishes them as a GitHub release (v0.1.0). Open: updates, profile library, CLAP

## Deviations from the original plan
- **Fixed engines instead of generated Faust code** for the known classes (Faust code generated per clone was
  too slow to compile). Faust remains for path B.
- **Fits in TypeScript** instead of Python tools.
- **Classification by rules** instead of an LLM; the LLM only takes over the cases without a class.
- **Distortion as a Wiener-Hammerstein model** instead of NAM; NAM remains for amps.
- **Reverb as an FDN in C++** instead of convolution or Faust.
- **Class-specific metrics in dB** instead of ESR/MR-STFT; those remain for path B.
- **Batch run** and **editor reconstruction** were not planned and were added.
- **Universal clone as a neural network** instead of an LLM writing Faust code: it works for any plugin without
  knowing what it is, and its quality is measured the same way for all.
- Delay and reverb were started before amps/NAM.

## Risks / expectations
- Very well clonable: EQs, compressors, limiters, simple distortions (overdrive, distortion, boosters).
- Inaccurate with the current distortion model: fuzz with strong level dependence, bitcrushers, amps with several stages.
- Usable, but not yet faithful across all control combinations: delays, reverbs.
- Only approximated: strongly time-variant/random effects, complex multi-effects.
- Only with path B (universal clone): multiband compressors, dynamic EQs, plugins without a class – as exact as
  the network can learn them; long memory and modulation remain hard.
- Misclassification leads to clones with the wrong model; the rating catches this only partly.
- The GUI is rebuilt as a layout (shapes, colours, controls), not pixel-exact; graphics of the original are not taken over.
- NAM training without a GPU is slow (minutes to hours per model).
- yabridge solves many cases without a clone; the app should offer it first.
