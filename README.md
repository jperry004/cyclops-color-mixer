# Cyclops Color Mixer

Defensive OrcaSlicer post-processing script for injecting `M165` Cyclops color-mix commands across the Z axis.

## What Changed

- Safer file handling with temp-file replacement and optional backups.
- More defensive validation for paths, mix ratios, and preview colors.
- Richer debug logging for scan stats, Z parsing, mix decisions, backups, and failures.
- Multiple waveform presets and configurable cycle counts across the full print height.
- CLI and Tkinter GUI in one script.

## Formula Presets

- `linear`: single fade from start to end, or repeating sawtooth ramps when cycles are greater than 1.
- `smoothstep`: a softer eased version of linear.
- `exponential`: starts gentle and finishes hard inside each cycle.
- `triangle`: sweeps up and back down for repeated back-and-forth mixing.
- `sine`: smooth wave motion between the mixes.
- `pulse`: bold, banded jumps for dramatic striping.
- `staircase`: stepped transitions with visible plateaus.
- `harmonic`: layered wave with extra ripples for a less mechanical pattern.

You can also add deterministic randomness on top of any preset. That lets you keep the overall waveform while breaking up the pattern a bit. Use the same seed to reproduce the same result later.

## Usage

```powershell
python .\cyclops_gradient_mixer.py "C:\path\to\part.gcode" --start-mix 0.10 --end-mix 0.85 --formula sine --cycles 4 --randomness 0.20 --seed 1337 --verbose
```

Overwrite the original file by omitting `--output`, or write a separate file:

```powershell
python .\cyclops_gradient_mixer.py "C:\path\to\part.gcode" --output "C:\path\to\part-mixed.gcode"
```

List the built-in formulas:

```powershell
python .\cyclops_gradient_mixer.py --list-formulas
```

Launch the GUI:

```powershell
python .\cyclops_gradient_mixer.py --gui
```

## Logging

By default the script writes `cyclops_color_mixer_debug.log` next to the output file. Use `--log-file` to override it.

## OrcaSlicer

Point OrcaSlicer's post-processing step at:

```text
python "C:\path\to\cyclops_gradient_mixer.py"
```

Or with mix settings:

```text
python "C:\path\to\cyclops_gradient_mixer.py" --start-mix 0.25 --end-mix 0.75 --formula triangle --cycles 3
```
