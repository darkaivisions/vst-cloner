# vst-cloner

![vst-cloner: plugin list with effect types and filters, a delay detected and measured, ready to build the clone](docs/images/app.png)

Use the effect plugins you bought on Linux: plugins are measured as a black box,
saved as an open profile (`.vcprofile`) and rebuilt from it as a free clone (LV2/VST3/CLAP).
No decompiled code, no extracted samples – only measured sound behaviour.

Overall plan and milestones: [PLAN.md](PLAN.md) · Profile format: [docs/profile-format.md](docs/profile-format.md)

**Status: milestones 6 and 7 in progress** – desktop app, capture host, profile format and LLM integration work.
Clones (VST3/LV2) exist for **parametric EQs**, **compressors/limiters**, **gates/expanders** and
**distortions** (overdrive/distortion), each with a rebuilt editor of the original.
**Delays** (stereo and ping-pong with a model per channel), **reverbs** (with the original's stereo width) and
**chorus/flanger/vibrato, tremolo and phaser** (an LFO moving the delay, the level or an allpass chain) can be cloned
in a first version (no rebuilt editor yet).
**Any other plugin** becomes a **universal clone**: a neural network, conditioned on all of its controls, is trained
on the GPU from the measurements (see below). Beside the network it measures paths of its own where a plugin has
them – echoes, reverb tails, an LFO-moved delay, a free LFO (tremolo, phaser, auto-pan), plain gains and delays
(balance, Haas), a quantiser and crosstalk between the channels. For a plugin with a class of its own, **Engine vs. network** builds both clones, compares them on the same settings
and keeps the one that sounds closer (see below).
Tested on Linux with native VST3/LV2 plugins and Windows plugins via yabridge; the Windows build (host, a clone built
with MSVC and checked end to end, installer) runs on GitHub Actions.

| Clone | Original | Deviation | Editor |
|---|---|---|---|
| Pro-Q 3 Clone | FabFilter Pro-Q 3 (yabridge) | 0.10 dB over 149 settings | 74 % structure, 98 % colour |
| Open Optical Clone | Open Optical (opto compressor) | 0.50 dB level curve over 44 settings, harmonics mostly ±2 dB | 82 % structure, 95 % colour |
| DirectionalCompressor Clone | IEM Directional Compressor | 0.71 dB level curve over 224 settings | 77 % structure, 96 % colour |
| GxBoss DS1 Clone | GxBoss DS1 (Guitarix, LV2) | fundamental 0.68 dB, harmonics 1.8 dB, small signal 1.23 dB | still rough |

Batch runs over all installed plugins of a class (without editor; dynamics and delays 23 Nov, reverbs 20 Nov,
distortions and EQs 16 Nov):

| Class | Plugins | Clone vs. original |
|---|---|---|
| Compressors, limiters, gates, expanders | 12 | 0.34–3.62 dB: 10 good or better, 1 usable, 1 without measurable compression (e.g. ZamComp 0.34 · OmniCompressor 0.35 · x42-dpl 0.40 · Open Optical 0.52 · GxCompressor 1.80 · ZamGate 1.84) |
| Delays (both channels) | 12 | 1.01–21.3 dB: 4 very good (Gxduck_delay 1.01 · ZamDelay 1.43 · Gxdigital_delay 1.89), 2 good (Tal-Dub-3 2.88 · GxEcho-Stereo 3.46), 3 usable (GxDelay-Stereo 4.28 · Gxduck_delay_st 4.60 · DualDelay 7.81), 2 inaccurate (GxTubeDelay, ZynEcho), 1 without a measurable echo |
| Reverbs | 19 | 1.48–6.97 dB: 12 good or better, 7 usable (e.g. ZamVerb 1.48 · Dragonfly Hall 1.67 · Tal-Reverb-III 1.68 · FdnReverb 4.08); stereo width within 2.5 dB of the original for all |
| Distortions | 73 | 0.06–18.4 dB: 46 good or better, 14 usable, 13 inaccurate (e.g. GxMicroAmp 0.06 · Wolf Shaper 0.44 · GxBoss DS1 1.15 · GxTubeScreamer 1.93) |
| EQs | 5 | 0.04–0.83 dB: IEM MultiEQ 0.04 · x42-eq 0.50 · ZamGEQ31 0.66 · GxBarkGraphicEQ 0.62 · GxGraphicEQ 0.83 |

Universal clone (as of 5 Dec; clone vs. original in the typical setting / in control combinations never trained on:
error-to-signal ratio in %, for modulation and reverb the phase-blind sound deviation in dB; 6 minutes of training,
those marked * 20 minutes – the app's default):

| Result | Plugins |
|---|---|
| very good | GxPhaser 0.07 / 0.59 % · x42 balance 0.05 / 0.78 % · LSP delay compensator 0.22 % · GxTubeScreamer 0.40 / 0.38 % · ZaMaximX2 0.70 / 1.02 % · GxBoss DS1 0.81 / 0.74 % · cheapdist 0.88 / 1.10 % · mda RoundPan 1.71 / 6.6 % · Calf Haas enhancer – / 0.13 % · GxTremolo 0.12 / 0.36 dB · drowaudio-flanger 0.26 / 0.67 dB |
| good | mda Combo* 3.67 / 26 % · ZamGate* 7.4 % · mda Bandisto* 8.46 / 21 % (stereo image 0.62 dB) · ZamDelay* 10.6 % · ZynChorus* 2.25 dB · MVerb 2.92 / 3.24 dB |
| inaccurate | mda Stereo* 17.6 % · ZamGEQ31* 25 % (its EQ class clone: 0.66 dB) · SwankyAmp* 26.8 / 48 % · mda RezFilter* 36 % |

Training time matters: from 6 to 20 minutes mda Combo went from 19.4 to 3.67 % and mda Bandisto from 18.2 to 8.46 %;
for the four inaccurate ones it hardly helped – there the method still lacks something. Before the network had its
echo, tail and modulation paths (19 Nov), Engine vs. network favoured the class engines for chorus, reverb and delay
(GxChorus 1.8 against 2.2 dB, MVerb 3.3 against 9.7 dB, ZamDelay 6.6 against 13.2 dB); MVerb's network clone is now
at 2.92 dB.

For reverbs and most delays, control combinations that were not measured on their own still deviate much more
(delays: 0.8–10 dB for seven plugins, otherwise 15–26 dB; reverbs: 2–16 dB).
Plugins that keep a state between two renders (11 of the 19 reverbs, 17 of the 73 distortions) are
measured automatically with a fresh instance per setting. If a plugin still settles after loading
(switch-on click), the capture extends the pre-roll; if a distortion is silent at its default setting, it looks for
a working point at which it makes sound.

## Installation

The app brings everything it runs on (Node.js, the capture host, the plugin templates, JUCE). It unpacks this once
on its first start into its data folder. **Building clones needs CMake and a C++ compiler on the system** – the app
checks for them at start and names the install command for your system if they are missing:

| System | Install once |
|---|---|
| Arch, CachyOS, Manjaro | `sudo pacman -S cmake base-devel` |
| Debian, Ubuntu, Mint | `sudo apt install cmake build-essential` |
| Fedora | `sudo dnf install cmake gcc-c++ make` |
| Windows | [Visual Studio Build Tools](https://visualstudio.microsoft.com/downloads/) with "Desktop development with C++" (includes CMake) |

Optional: **Xvfb** (rebuilding the original's editor without a window on your desktop), **Tesseract** (reading its
texts), **yabridge** (Windows plugins on Linux), **Ninja** (faster builds), **Python with PyTorch** for the
universal clone (set up from the app).

- **Linux – AppImage:** `npm run app:appimage` builds `vst-cloner_<version>_amd64.AppImage` (about 175 MB) in
  `apps/desktop/src-tauri/target/release/bundle/appimage/`; make it executable and start it.
- **Downloads:** every tag `v*` builds the Windows installer and the Linux AppImage and publishes them as a
  [GitHub release](https://github.com/darkaivisions/vst-cloner/releases) (0.x versions as pre-releases).
- **Windows – installer:** every push also builds it on GitHub Actions ([Windows workflow](https://github.com/darkaivisions/vst-cloner/actions/workflows/windows.yml),
  artifact "vst-cloner-windows-installer", about 58 MB).

Plugins are found in the usual folders (`~/.vst3`, `~/.lv2`, `/usr/lib/vst3`, `/usr/lib/lv2` …; on Windows
`C:\Program Files\Common Files\VST3`). Clones are installed to `~/.vst3` and `~/.lv2` when you tick
"Install".

## Development

- Node.js ≥ 22.18 (TypeScript runs directly, no build step)
- CMake ≥ 3.22 and a C++20 compiler (GCC/Clang on Linux, MSVC on Windows)
- for the app: Rust (`cargo`) and, on Linux, WebKitGTK 4.1

## Setup

```bash
npm install
npm run host:configure      # downloads JUCE 9.0.5
npm run host:build
```

With an existing JUCE checkout: `cmake -S host -B host/build -DVCH_JUCE_DIR=/path/to/JUCE`.

## Desktop app

```bash
npm run app        # starts the app (the Rust part is compiled the first time)
```

Three sections: **Clone** (choose a plugin → measure → build the clone), **Library** (saved profiles:
rebuild a clone without the original, export, import) and **AI models** (providers, keys, roles,
test). At the bottom, the **log** shows every step, grouped by phase; "Details" also shows the
output of the compiler and the host.

The library's profile details replay the **editor recognition**: the original's editor as it opens, every control
moved through its range and the level meters filmed while a sine rises from silence – with the recognised controls
and displays drawn over the pictures. While a clone rebuilds the editor, a **live preview** under the progress bar
shows the invisible capture as it happens.

![Live view: Open Optical measured, its editor following every setting, the level over time and the transfer curve](docs/images/live.png)

Beside the three steps, the **live view** shows what the running job is doing, and keeps the last state when it
ends: the original's editor, opened a second time invisibly, follows every measured setting (measuring is not
slower for it – only the newest setting is shown), the controls of that setting, the level over time of test signal
and plugin output, and per effect class the frequency response, the transfer curve or the spectrum. While a clone is
verified it draws the clone over the original with the deviation per setting; while a network trains, its training
error and validation; at the end the clone's rebuilt editor.

The plugin list and the library show what kind of effect each plugin is (EQ, Dynamics, Distortion, Delay,
Modulation, Reverb, Filter, Phaser … – highlighted where vst-cloner has an engine of its own for it) and filter by it;
the plugin list also by format and without the own clones. Every plugin is loaded once for this in the background
(about 40 ms natively) and the result is cached until the plugin changes.

In the Clone section the app picks the measurement mode that fits the plugin: **EQ**, **Dynamics**,
**Distortion**, **Delay**, **Modulation** (chorus, flanger, vibrato), **Reverb** or **Universal** (the network,
for everything else). Plugins whose category names another effect class are not classified as a compressor or
distortion. For a plugin with a class of its own, **Engine vs. network** measures and builds both clones in one go,
plays the same random settings through both and keeps the one that sounds closer; the result names the winner,
says why in a sentence and lists both with their sound deviation (phase-blind, dB) and waveform error (%). The
universal clone's result also shows the sound deviation next to the waveform error. While measuring, the
progress bar also names the preliminary steps (repeatability, working point, switch search); below it the app shows
whether the plugin is measured with a fresh instance per setting and which controls were detected as hidden switches. For EQs
the result also shows the deviation with several bands at once. When cloning, the app can also **rebuild the original's editor** (the original
is opened invisibly once for this, see below). "Capture the editor again" and "Fit the model again" replace an editor or model
already stored in the profile, e.g. after the detection has improved. Images open enlarged inside the app with a click.

Profiles and clones are kept in `~/.local/share/vst-cloner/` (Windows: `%APPDATA%\vst-cloner`).
Started from the project folder (`npm run app`), the app runs on its sources; the AppImage and the Windows installer
bring their own copy (see [Installation](#installation)).
If CMake or a compiler is missing, a banner names what is missing, what it is for and how to install it, with
"Check again" after installing.

## Usage (command line)

```bash
# What is inside the plugin?
npm run vch -- info ~/.vst3/MyPlugin.vst3

# What would be measured?
npm run vch -- plan ~/.vst3/MyPlugin.vst3

# Measure and save a profile
npm run vch -- capture ~/.vst3/MyPlugin.vst3 -o my-plugin.vcprofile

# Check / unpack a profile
npm run vch -- inspect my-plugin.vcprofile
npm run vch -- extract my-plugin.vcprofile ./unpacked
```

Or directly: `node capture/bin/vch.ts …`

### Cloning an EQ

```bash
# 1. Measure the EQ (own plan: every filter shape at several frequencies, gains and Q values)
npm run vch -- capture ~/.vst3/MyEQ.vst3 --class eq --tail 0.25 -o my-eq.vcprofile

# 2. Build the clone, compare it with the original and optionally install it
npm run vch -- clone my-eq.vcprofile -o ./my-eq-clone --install
```

Detected are EQs with numbered bands ("Band 1 Frequency", "Gain 3"), bands with a fixed shape
("Lowshelf Gain", "Highpass Frequency") and graphic EQs ("32Hz", "G7"). Bands with different
filter shapes are measured separately; for bands without a shape selector and for the sliders of graphic EQs
the fit determines shape, frequency, Q and gain scale from the measurement. A few settings with several
bands at once check whether the bands add up as in the model.

The clone is a standalone VST3 and LV2 plugin with the same parameter names and control ranges
as the original (same normalised values → same setting). Steps:

1. **Analysis:** frequency response of every render from its impulse response.
2. **Fit:** for every filter shape, the filter design (bilinear or "matched" without cramping near Nyquist),
   the frequency/Q definition and the Q curve are determined. Part of the renders is used only as a cross-check.
3. **Build:** a fixed C++ EQ engine (`plugin-template/eq`) receives the model as a data file.
   First build about a minute, seconds afterwards.
4. **Verification:** the finished clone is measured with all settings and compared with the original.

Model and report are saved in the profile (`model/eq.json`, `report.json`); running
`vch clone` again then builds the clone without a new analysis. Single steps: `vch analyze`, `vch verify`.

Supported shapes: bell, low/high shelf, low/high cut (6–96 dB/oct and "brickwall" as a fitted
elliptic filter), notch, band pass, tilt shelf, flat tilt. Parameter changes are smoothed
(no clicks while turning). Unsupported shapes are passed through by the clone; the report lists them.

In the clone's editor, a click into the curve adds a band; dragging changes frequency/gain, the mouse wheel the Q,
a right-click removes the band. For the selected band a bar with shape, frequency, gain, Q
and slope appears.

### Cloning a compressor

```bash
# 1. Measure the compressor (level staircase, bursts, long pauses; every control on its own + random combinations)
npm run vch -- capture ~/.vst3/MyCompressor.vst3 --class dynamics -o my-comp.vcprofile

# 2. Build the clone (vch clone detects compressor profiles by itself), with editor
npm run vch -- clone my-comp.vcprofile -o ./my-comp-clone --gui --install
```

The model reproduces a compressor at control rate (32 samples, causal): detector (RMS or peak,
feed-forward or feedback, with energy averaging), curve with a soft knee, attack, fast
release and a programme-dependent slow memory (opto behaviour). On top of that comes the tone:
a tanh saturation and the ripple of the detector, which colours compressed signals with harmonics.
The fit picks the variant by itself; every control is mapped onto the model values through a table.
Random combinations that are never used for fitting serve as a cross-check. The plugin
(`plugin-template/dynamics`) computes sample-exactly like the TypeScript model.

### Cloning a distortion

```bash
# 1. Measure the distortion (sine level staircases at several frequencies, noise, quiet sweep)
npm run vch -- capture /usr/lib/lv2/gx_bossds1.lv2 --class distortion -o my-ds1.vcprofile

# 2. Build the clone (vch clone detects distortion profiles by itself)
npm run vch -- clone my-ds1.vcprofile -o ./my-ds1-clone --gui
```

The model is a Wiener-Hammerstein chain: input gain → pre-filter (high-pass, two bells,
low-pass) → soft, asymmetric clipping with hard "supply rails" → post-filter (bell,
high shelf, low- and high-pass) → output level. For every control the fit chooses which parts of the model
it changes (for the DS1: LEVEL only the output, TONE the post-filter, DRIVE the input and the pre-filter); the fit
runs in parallel worker threads (~2 min). The latency of the original is measured and reproduced. The
plugin (`plugin-template/distortion`) computes sample-exactly like the TypeScript model.

### Cloning any plugin (universal clone)

```bash
npm run vch -- neural-setup                      # once: Python environment with PyTorch (~3 GB)
npm run vch -- capture ~/.vst3/Anything.vst3 --class neural --tail 0.5 -o anything.vcprofile
npm run vch -- clone anything.vcprofile -o ./anything-clone --minutes 20
```

The universal clone does not need to know what the plugin is. The measurement sets **all controls at random**
in every setting (128–800 settings depending on the number of controls, plus 32 of their own as a cross-check)
and plays a ~7 s test signal through each: noise at four levels, a quiet and a loud sweep, level steps, a tone
burst and an impulse. From that, a recurrent network (LSTM with 64 units) learns how the plugin turns its input
into its output at every setting: the controls enter as inputs and, through a small second network (FiLM), scale
and shift what the LSTM computes – a level or drive control acts multiplicatively, which a plain extra input learns
badly. Training runs with PyTorch on the graphics card (CUDA) or, slower, on the CPU; `--minutes` sets the time.

The plugin (`plugin-template/neural`) computes the same network in plain C++ (about 5 % of a CPU core per
channel) and matches the PyTorch model exactly. At other host sample rates it converts to the trained rate and
back (with anti-alias filters above it) and reports the latency. The comparison with the original is the
error-to-signal ratio over all settings: the energy of the difference against the energy of the original.

A network of this size cannot remember long, so the test signal also ends with a train of clicks and with noise
in one input at a time, and the measurements are searched for structure the network gets as a path of its own:

- **Echo path:** delays from the impulse responses (echo time and feedback over the controls, per channel where
  the channels differ); **tail path:** a reverb tail as decaying octave-band noise set by the controls, with its
  stereo width; both together for a delay into a reverb.
- **Modulation path:** an LFO-moved delay read off the clicks' answers (chorus, flanger, with feedback);
  **LFO path:** an LFO the network hears as sine and cosine of its phase – phasers, tremolos (from the level over the
  noise), auto-panners (the click's signed gain), free LFOs with their phase measured per render.
- **Linear path:** gains and delays over the knobs instead of a network where every output is the inputs at a few
  taps (balance, Haas, delay compensation, channel swaps, mid/side).
- **Crosstalk:** where an output answers the other input, each channel's network hears both inputs.
- Smaller things: a quantiser for bit crushers, a level history (six followers from 5 ms to 3 s) for compressors, a
  DC blocker on the output.

Verification compares each channel with its own and reports how far the stereo image is off. Up to 32 controls are
followed (for larger plugins the strongest; the rest stay at their default).

In the app, **Universal** is the measurement mode for every plugin without a known effect class; the training
environment can be set up from there. Where a class engine exists, `vch best` builds both and picks the closer one
(below).

### Gates and expanders

Gates, expanders and duckers use the same measurement and the same command as compressors; the fit
picks the curve (attenuation below the threshold, optionally with a range) by itself. Multiband compressors and
dynamic EQs are detected and not cloned – the single-band model cannot represent them.

### Cloning delays and reverbs

```bash
npm run vch -- capture /usr/lib/lv2/MyDelay.lv2 --class delay -o my-delay.vcprofile
npm run vch -- capture ~/.vst3/MyReverb.vst3 --class reverb -o my-reverb.vcprofile
npm run vch -- clone my-delay.vcprofile -o ./my-delay-clone
```

- **Delay:** an impulse with long silence (plus a noise burst) is measured. The model is a delay line
  with feedback, low-/high-pass in the loop and in the wet path, plus dry and wet levels; the comparison uses
  the level over time and frequency band. Twelve combination renders show the fit whether several
  time controls multiply (tempo and note value) or add up (delay and offset). Before the measurement,
  a survey samples every control reported as continuous at 61 positions and so finds hidden selectors
  (note values, "x2", sync), which are then measured like real switches.
- **Ducking delays** (the echo is turned down while the input is loud; recognised by name or by attack and
  release controls): the impulse is quiet (−40 dB) so that it does not trigger the ducking, and a quiet probe tone
  runs through the delay while tone bursts at rising levels and a loud impulse trigger it – the probe's echo shows
  the echo's gain at every moment. The model adds a level detector (peak with release, then attack), a threshold
  and a glide of the echo's gain; the loop itself is not ducked. Every render gets a fresh instance.
- **Reverb:** an impulse and its decay are measured. The model is a feedback delay network behind
  a pre-delay that reproduces the decay as it sounds: level and decay time in three bands,
  dry level, onset of the decay. The comparison uses the decay curves per band.

- **Chorus, flanger, vibrato** (`--class modulation`): the delay measurement plus a train of clicks, one every
  40 ms for 5 s. The time of each click's repeat traces the LFO that moves the delay time: centre, depth, rate and
  phase are fitted per setting (delays longer than the click spacing are unfolded with the impulse response), and
  the LFO's start is found across all renders. The clone is the delay engine with that LFO. The comparison
  aligns the LFO's phase – where an LFO stands when the music starts is inaudible.

Switches with up to four positions get a model of their own per position when that matches the cross-check
clearly better (dynamics and delay).

### Class engine or network: `vch best`

```bash
npm run vch -- best /usr/lib/lv2/SomeChorus.lv2 -o ./some-chorus [--minutes 20] [--install]
npm run vch -- compare reference.vcprofile a.vcprofile "A Clone.lv2" b.vcprofile "B Clone.lv2"
```

![Engine vs. network: a chorus cloned with its modulation engine and as a network, both compared on the same settings](docs/images/compare.png)

`vch best` (in the app: **Engine vs. network**) recognises the class of a plugin, clones it with that class's engine and as a universal clone, renders
both with the same settings (those of the network's measurement: all controls at random) and keeps the one that
sounds closer to the original. The measure is the **spectral deviation**: level differences of third-octave bands
in frames of 85 ms, in dB, which ignores the phase – a reverb whose tail differs sample by sample but sounds the
same is not counted as wrong. The error-to-signal ratio is shown next to it. On 19 Nov, before the network's own
paths, the delay engine won on ZamDelay
(6.6 against 13.2 dB: the network hardly makes echoes), on MVerb the reverb engine (3.3 against 9.7 dB), on
GxChorus the modulation engine (1.8 against 2.2 dB). `vch compare` does the comparison for clones that exist already.

### All plugins of a class (batch)

```bash
npm run vch -- batch --class dynamics -o ./batch-dynamics [--match <regex>] [--limit <n>] [--gui]
```

Measures and clones every installed plugin of the class (`eq`, `dynamics`, `distortion`, `delay`, `modulation`, `reverb`)
without installing anything: 60 s time limit for loading, 15 min per plugin, one log per plugin,
`report.md`/`report.json` after every plugin. A new run continues where the last one stopped. The report also names which
plugins were assigned to another class or to none, and which could not be loaded.

### Rebuilding the editor

With `--gui` (or the option in the app), `vch-gui` opens the original's editor invisibly (on
Linux in Xvfb), moves every control on its own and derives a layout from the images: knobs,
sliders, switches, selectors, value displays, EQ curve, areas, lines and texts (read with tesseract
if installed), round areas with rings and spokes, and vertically set words. Knobs keep their
rim, coloured outline, tick marks, centre cap, direction of travel (including anticlockwise and full turns) and
value arcs that start from a centre position.
Switches and menus that a plugin reports as continuous parameters are recognised by their value texts
and become real choice parameters in the clone. For compressors a test tone also runs through the
original to find and calibrate the gain reduction needle and level bars. Only the layout is saved (`model/gui.json`),
no graphics of the original. The clone ↔ original comparison is kept as an image in the cache.

Transfer curves and time graphs in the clone carry numbers: the original's own scale where its numbers can be read
(only those that line up as an even scale are taken), otherwise the clone labels its own grid.

The recognition is measured on a bench of real editors (`vch gui-bench`, labels in `clone/test/gui-bench/`): on
10 compressor and gate editors 96 % of the controls are recognised as the right kind and 99 % are found, 97 % of
the displays (as of 23 Nov).

`--refit-gui` captures the editor again instead of using the layout stored in the profile.

Additionally required: `xorg-server-xvfb`, optionally `tesseract` with `tesseract-data-eng`/`-deu`.
Notices that a plugin draws into its editor when it opens (e.g. FabFilter trial version) are closed by
`vch-gui` with a click on "Evaluate".

### Plugins with many parameters

Multiband plugins often have hundreds of parameters whose bands have to be activated first.
`--set` fixes values for all renders, `--include` selects the parameters
to measure:

```bash
npm run vch -- capture ~/.vst3/yabridge/"My EQ.vst3" -o eq-band1.vcprofile \
  --set "Band 1 Used=Used" --set "Band 1 Enabled=Enabled" \
  --include "^Band 1 (Frequency|Gain|Q|Shape)$" --points 7 --random 8
```

Values for `--set` are normalised numbers (0…1) or display texts of discrete parameters.
Since milestone 3 the app creates such plans automatically depending on the effect class.

### Windows plugins

- **On Linux via yabridge:** pass the yabridge folder (e.g. `~/.vst3/yabridge/…`). In the app, the plugin list marks
  them "Windows"; selecting one first plays a second of audio through it and says whether the original already runs
  on your system – then your DAW can use it as it is, and a clone is a choice (native, no Wine). Example: with Wine
  11.22 and yabridge 5.1.1, FabFilter Pro-Q 3 loads but stays silent.
- **On Windows:** build vch-host with CMake/MSVC and capture there, then
  process the profile further on Linux.

## Setting up AI models

The clones so far are built without AI. The later builder agent (milestone 7, for plugins without a matching
effect class) can use local and cloud models. Metadata (context length,
tool support, prices) comes from the provider itself and the daily updated
[models.dev](https://models.dev) catalogue.

```bash
npm run vch -- llm status                 # overview: providers, keys, roles, local servers
npm run vch -- llm discover --add         # take over running local servers (Ollama, LM Studio, …)
npm run vch -- llm add anthropic          # add a cloud provider
npm run vch -- llm key anthropic          # store an API key in the system keychain
npm run vch -- llm models ollama          # models with context, tools, prices
npm run vch -- llm test ollama/qwen3:8b   # live test: text, tool calls, structured output
npm run vch -- llm role builder anthropic/claude-sonnet-5
```

- **Providers:** OpenAI, Anthropic, Google Gemini, Mistral, OpenRouter, Ollama, LM Studio,
  llama.cpp, vLLM and any OpenAI-compatible endpoint (`vch llm add custom --base-url …
  --catalog <models.dev-id>`, e.g. Groq or DeepSeek).
- **Roles:** `analyst` (evaluates plugin metadata with REA, "dirty room") and `builder`
  (writes the clone code only from the specification and the measurements, "clean room").
- **Keys** are kept in the system keychain (GNOME Keyring/KWallet, Windows Credential Manager),
  never in configuration files. Environment variables such as `ANTHROPIC_API_KEY` take precedence.
  `vch llm key` asks for the key without echoing it – best run it in a normal terminal.
- **Ollama:** for long agent sessions, set `OLLAMA_CONTEXT_LENGTH=32768`.

## Structure

```
host/      vch-host: C++20/JUCE 9, headless. Loads VST3/LV2, renders offline.
           Output as JSON lines on stdout (plugin output is redirected to stderr).
profile/   JSON schemas, reader/writer with checksums, WAV I/O
capture/   test signals, measurement plan, driving vch-host, CLI `vch`
agent/     LLM providers (Vercel AI SDK), models.dev catalogue, keychain, capability tests, roles
clone/     analysis, measurement plans, fits and code generators: eq/ (filter fit), dynamics/ (compressor model),
           distortion/ (Wiener-Hammerstein model, parallel fit), delay/ (delay line with feedback),
           reverb/ (feedback delay network), batch.ts (classification, batch run),
           neural/ (universal clone: plan, training runner, code generation, verification),
           gui/ (editor analysis, text recognition), dsp/ (biquads, elliptic filters, optimisers);
           plugin build and comparison with the original
plugin-template/
           eq/        C++/JUCE EQ engine (formulas identical to clone/src/dsp/biquad.ts)
           dynamics/  C++/JUCE compressor engine (identical to clone/src/dynamics/model.ts)
           distortion/ C++/JUCE distortion engine (identical to clone/src/distortion/model.ts)
           delay/     C++/JUCE delay engine (identical to clone/src/delay/model.ts)
           reverb/    C++/JUCE reverb engine (identical to clone/src/reverb/model.ts)
           neural/    the trained network in C++ (identical to dsp/neural/train.py), sample-rate adapter
           common/    parameters and rebuilt editor, shared by all templates
host/      also vch-gui: opens plugin editors invisibly and takes screenshots
dsp/neural/ train.py: trains the universal clone's network (PyTorch)
bridge/    JSON-lines interface between the app and the packages (jobs, progress, log)
apps/desktop/
           Tauri app: web UI (TypeScript) + Rust shell that starts the bridge
```

## Tests

```bash
npm run typecheck
npm test
VCH_TEST_PLUGIN=~/.vst3/MyPlugin.vst3 npm test   # including a capture with a real plugin
VCH_TEST_MODEL=ollama/qwen3:8b npm test           # including a live test of a model
VCH_TEST_BUILD=1 npm test                         # including a plugin build and engine comparison
```

## Licence

GPL-3.0-or-later (vch-host uses JUCE under GPLv3).
