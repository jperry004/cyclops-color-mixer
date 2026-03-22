#!/usr/bin/env python3
"""
Cyclops / OrcaSlicer Post-Processing Script: Z-Axis Gradient Mixer
Version 4.0.0
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    import tkinter as tk
    from tkinter import colorchooser, filedialog, messagebox, ttk
except ImportError:
    tk = None


SCRIPT_VERSION = "0.1.0"
LOGGER_NAME = "cyclops_color_mixer"
DEFAULT_FORMULA = "linear"
DEFAULT_CYCLES = 1
DEFAULT_RANDOMNESS = 0.0
DEFAULT_RANDOM_SEED = 1337
FORMULA_CHOICES = (
    "linear",
    "smoothstep",
    "exponential",
    "triangle",
    "sine",
    "pulse",
    "staircase",
    "harmonic",
)
FORMULA_DESCRIPTIONS = {
    "linear": "Simple ramp from start mix to end mix. Repeats as a sawtooth when cycles > 1.",
    "smoothstep": "Like linear, but eased in and out so the transitions feel softer.",
    "exponential": "Slow start, aggressive finish. Good when you want the stronger color later in each cycle.",
    "triangle": "Back-and-forth sweep between the two mixes with hard linear direction changes.",
    "sine": "Smooth oscillation between mixes. Great for soft waves across the print.",
    "pulse": "Mostly low/high blocks with sharp jumps for bold striping bands.",
    "staircase": "Quantized ramp that climbs in visible steps instead of a continuous fade.",
    "harmonic": "A layered wave with a main swell plus extra ripples for a more organic blend.",
}
Z_PATTERN = re.compile(r"\bZ\s*([-+]?\d*\.?\d+)", re.IGNORECASE)
MIX_TEMPLATE = "M165 A{tool0:.4f} B{tool1:.4f} ; Tool0 {tool0_pct:5.1f}% | Tool1 {tool1_pct:5.1f}%\n"


@dataclass(frozen=True)
class ProcessingConfig:
    input_path: Path
    output_path: Path
    start_mix: float
    end_mix: float
    formula: str = DEFAULT_FORMULA
    cycles: int = DEFAULT_CYCLES
    randomness: float = DEFAULT_RANDOMNESS
    seed: int = DEFAULT_RANDOM_SEED
    create_backup: bool = True
    dry_run: bool = False


@dataclass
class ScanStats:
    total_lines: int = 0
    comment_lines: int = 0
    z_candidate_lines: int = 0
    z_matches: int = 0
    z_transitions: int = 0


@dataclass
class ProcessSummary:
    min_z: float
    max_z: float
    mix_commands_inserted: int
    backup_path: Optional[Path]
    log_path: Path
    total_lines: int
    formula: str
    cycles: int
    randomness: float


def normalize_hex_color(value: str) -> str:
    color = value.strip().lstrip("#")
    if len(color) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in color):
        raise ValueError(f"Invalid hex color: {value!r}")
    return f"#{color.upper()}"


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    normalized = normalize_hex_color(hex_color)
    return tuple(int(normalized[i : i + 2], 16) for i in (1, 3, 5))


def clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def validate_mix_ratio(value: float, label: str) -> float:
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"{label} must be between 0.0 and 1.0, got {value}")
    return value


def validate_cycles(value: int) -> int:
    if value < 1:
        raise ValueError(f"cycles must be 1 or greater, got {value}")
    return value


def validate_formula(value: str) -> str:
    formula = value.strip().lower()
    if formula not in FORMULA_DESCRIPTIONS:
        raise ValueError(f"Unknown formula {value!r}. Use one of: {', '.join(FORMULA_CHOICES)}")
    return formula


def validate_randomness(value: float) -> float:
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"randomness must be between 0.0 and 1.0, got {value}")
    return value


def color_fader(c1: str, c2: str, mix: float) -> str:
    rgb1 = hex_to_rgb(c1)
    rgb2 = hex_to_rgb(c2)
    blend = clamp(mix, 0.0, 1.0)
    rgb = tuple(round((1.0 - blend) * rgb1[i] + blend * rgb2[i]) for i in range(3))
    return f"#{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"


def strip_inline_comment(line: str) -> str:
    return line.split(";", 1)[0]


def extract_z_value(line: str) -> Optional[float]:
    code = strip_inline_comment(line)
    if not code.strip():
        return None
    match = Z_PATTERN.search(code)
    if not match:
        return None
    return float(match.group(1))


def ensure_parent_dir(path: Path) -> None:
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)


def choose_backup_path(target: Path) -> Path:
    candidate = target.with_name(target.name + ".bak")
    if not candidate.exists():
        return candidate

    for index in range(1, 1000):
        candidate = target.with_name(f"{target.name}.bak{index}")
        if not candidate.exists():
            return candidate

    raise RuntimeError(f"Could not find an available backup name for {target}")


def resolve_paths(input_path: str, output_path: Optional[str]) -> tuple[Path, Path]:
    source = Path(input_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Input G-code file not found: {source}")

    destination = Path(output_path).expanduser().resolve() if output_path else source
    ensure_parent_dir(destination)
    return source, destination


def choose_log_path(input_path: Path, output_path: Path, explicit_log_path: Optional[str]) -> Path:
    if explicit_log_path:
        log_path = Path(explicit_log_path).expanduser().resolve()
        ensure_parent_dir(log_path)
        return log_path

    preferred_dir = output_path.parent if output_path.parent.exists() else input_path.parent
    return preferred_dir / "cyclops_color_mixer_debug.log"


def get_logger_file_path(logger: logging.Logger) -> Path:
    for handler in logger.handlers:
        if isinstance(handler, logging.FileHandler):
            return Path(handler.baseFilename)
    raise RuntimeError("Logger does not have a file handler attached.")


def setup_logging(log_path: Path, verbose: bool = False) -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s")

    file_handler = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    logger.debug("Logger initialized")
    logger.debug("Log file path: %s", log_path)
    return logger


def analyze_z_range(input_path: Path, logger: logging.Logger) -> tuple[float, float, ScanStats]:
    min_z = float("inf")
    max_z = float("-inf")
    last_z: Optional[float] = None
    stats = ScanStats()

    logger.info("Scanning Z range from %s", input_path)
    with input_path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line_number, line in enumerate(handle, start=1):
            stats.total_lines += 1

            stripped = line.lstrip()
            if stripped.startswith(";"):
                stats.comment_lines += 1
                continue

            if "Z" not in line and "z" not in line:
                continue

            stats.z_candidate_lines += 1
            z_value = extract_z_value(line)
            if z_value is None:
                logger.debug("Line %s contained Z text but no parseable Z value", line_number)
                continue

            stats.z_matches += 1
            if z_value < 0:
                logger.debug("Ignoring negative Z %.4f at line %s", z_value, line_number)
                continue

            if last_z is None or abs(z_value - last_z) > 0.001:
                stats.z_transitions += 1
                last_z = z_value

            if z_value < min_z:
                min_z = z_value
                logger.debug("New min Z %.4f found at line %s", z_value, line_number)
            if z_value > max_z:
                max_z = z_value
                logger.debug("New max Z %.4f found at line %s", z_value, line_number)

    if min_z == float("inf"):
        raise ValueError("No valid non-negative Z heights were found in the G-code.")

    logger.info("Z scan complete: min_z=%.4f, max_z=%.4f", min_z, max_z)
    logger.debug(
        "Scan stats: total_lines=%s, comment_lines=%s, z_candidate_lines=%s, z_matches=%s, z_transitions=%s",
        stats.total_lines,
        stats.comment_lines,
        stats.z_candidate_lines,
        stats.z_matches,
        stats.z_transitions,
    )
    return min_z, max_z, stats


def cycle_progress(progress: float, cycles: int) -> tuple[int, float]:
    bounded = clamp(progress, 0.0, 1.0)
    total_cycles = validate_cycles(cycles)

    if bounded >= 1.0:
        return total_cycles, 1.0

    scaled = bounded * total_cycles
    cycle_index = int(math.floor(scaled)) + 1
    local_progress = scaled - math.floor(scaled)
    return cycle_index, local_progress


def evaluate_formula(formula: str, local_progress: float) -> float:
    x = clamp(local_progress, 0.0, 1.0)

    if formula == "linear":
        return x
    if formula == "smoothstep":
        return x * x * (3.0 - 2.0 * x)
    if formula == "exponential":
        curve = 4.0
        return (math.exp(curve * x) - 1.0) / (math.exp(curve) - 1.0)
    if formula == "triangle":
        return 1.0 - abs(2.0 * x - 1.0)
    if formula == "sine":
        return 0.5 - 0.5 * math.cos(2.0 * math.pi * x)
    if formula == "pulse":
        if x < 0.18:
            return 0.0
        if x < 0.50:
            return 1.0
        if x < 0.82:
            return 0.35
        return 0.0
    if formula == "staircase":
        steps = 6
        return round(x * (steps - 1)) / (steps - 1)
    if formula == "harmonic":
        value = 0.5
        value += 0.35 * math.sin((2.0 * math.pi * x) - (math.pi / 2.0))
        value += 0.15 * math.sin((6.0 * math.pi * x) - (math.pi / 2.0))
        return clamp(value, 0.0, 1.0)

    raise ValueError(f"Unsupported formula: {formula}")


def deterministic_noise(seed: int, formula: str, progress: float, cycle_index: int) -> float:
    bucket = round(clamp(progress, 0.0, 1.0) * 100000)
    payload = f"{seed}:{formula}:{cycle_index}:{bucket}".encode("utf-8")
    digest = hashlib.blake2b(payload, digest_size=8).digest()
    return int.from_bytes(digest, "big") / float(2**64 - 1)


def apply_randomness(waveform: float, randomness: float, seed: int, formula: str, progress: float, cycle_index: int) -> float:
    amount = validate_randomness(randomness)
    if amount <= 0.0:
        return waveform

    noise = deterministic_noise(seed, formula, progress, cycle_index)
    jitter = (noise - 0.5) * amount
    return clamp(waveform + jitter, 0.0, 1.0)


def calculate_mix(
    progress: float,
    start_mix: float,
    end_mix: float,
    formula: str,
    cycles: int,
    randomness: float = DEFAULT_RANDOMNESS,
    seed: int = DEFAULT_RANDOM_SEED,
) -> tuple[float, int, float, float]:
    cycle_index, local_progress = cycle_progress(progress, cycles)
    waveform = evaluate_formula(formula, local_progress)
    waveform = apply_randomness(waveform, randomness, seed, formula, progress, cycle_index)
    mix = clamp(start_mix + (end_mix - start_mix) * waveform, 0.0, 1.0)
    return mix, cycle_index, local_progress, waveform


def build_mix_command(tool1_mix: float) -> str:
    tool1 = clamp(tool1_mix, 0.0, 1.0)
    tool0 = 1.0 - tool1
    return MIX_TEMPLATE.format(
        tool0=tool0,
        tool1=tool1,
        tool0_pct=tool0 * 100.0,
        tool1_pct=tool1 * 100.0,
    )


def build_mix_marker(current_z: float, formula: str, cycle_index: int, cycles: int, first_injection: bool) -> str:
    if first_injection:
        return f"; === CYCLOPS MIX INITIAL | formula={formula} | cycle=1/{cycles} ===\n"
    return f"; === CYCLOPS MIX @ Z={current_z:.3f} mm | formula={formula} | cycle={cycle_index}/{cycles} ===\n"


def process_gcode(config: ProcessingConfig, logger: logging.Logger) -> ProcessSummary:
    validate_mix_ratio(config.start_mix, "start_mix")
    validate_mix_ratio(config.end_mix, "end_mix")
    formula = validate_formula(config.formula)
    cycles = validate_cycles(config.cycles)
    randomness = validate_randomness(config.randomness)

    logger.info("Starting Cyclops gradient processing")
    logger.debug("Config: %s", config)
    logger.info("Waveform preset: %s", formula)
    logger.info("Requested cycles across model height: %s", cycles)
    logger.info("Randomness amount: %.3f (seed=%s)", randomness, config.seed)

    min_z, max_z, stats = analyze_z_range(config.input_path, logger)
    z_span = max_z - min_z
    temp_path: Optional[Path] = None
    backup_path: Optional[Path] = None

    logger.info("Writing processed output to %s", config.output_path)
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            delete=False,
            dir=str(config.output_path.parent),
            newline="",
            suffix=".tmp",
        ) as temp_handle:
            temp_path = Path(temp_handle.name)
            logger.debug("Created temporary file at %s", temp_path)

            current_z: Optional[float] = None
            last_mix: Optional[float] = None
            mix_count = 0
            first_injection = True
            min_mix_seen = 1.0
            max_mix_seen = 0.0

            with config.input_path.open("r", encoding="utf-8", errors="ignore") as source:
                for line_number, line in enumerate(source, start=1):
                    z_value = extract_z_value(line)
                    if z_value is not None and z_value >= 0:
                        if current_z is None or abs(z_value - current_z) > 0.001:
                            current_z = z_value
                            fraction = 0.0 if abs(z_span) < 1e-9 else clamp((current_z - min_z) / z_span, 0.0, 1.0)
                            mix, cycle_index, local_progress, waveform = calculate_mix(
                                progress=fraction,
                                start_mix=config.start_mix,
                                end_mix=config.end_mix,
                                formula=formula,
                                cycles=cycles,
                                randomness=randomness,
                                seed=config.seed,
                            )
                            min_mix_seen = min(min_mix_seen, mix)
                            max_mix_seen = max(max_mix_seen, mix)

                            should_inject = first_injection or last_mix is None or abs(mix - last_mix) > 0.003
                            logger.debug(
                                (
                                    "Line %s Z=%.4f fraction=%.5f cycle=%s/%s local=%.5f "
                                    "waveform=%.5f mix=%.5f should_inject=%s"
                                ),
                                line_number,
                                current_z,
                                fraction,
                                cycle_index,
                                cycles,
                                local_progress,
                                waveform,
                                mix,
                                should_inject,
                            )

                            if should_inject:
                                temp_handle.write(
                                    build_mix_marker(current_z, formula, cycle_index, cycles, first_injection)
                                )
                                temp_handle.write(build_mix_command(mix))
                                temp_handle.write("\n")
                                mix_count += 1
                                last_mix = mix
                                first_injection = False

                    temp_handle.write(line)

        if config.dry_run:
            logger.info("Dry run enabled; output file was not replaced")
            if temp_path and temp_path.exists():
                temp_path.unlink()
            return ProcessSummary(
                min_z=min_z,
                max_z=max_z,
                mix_commands_inserted=mix_count,
                backup_path=None,
                log_path=get_logger_file_path(logger),
                total_lines=stats.total_lines,
                formula=formula,
                cycles=cycles,
                randomness=randomness,
            )

        if config.create_backup and config.output_path.exists():
            backup_path = choose_backup_path(config.output_path)
            shutil.copy2(config.output_path, backup_path)
            logger.info("Backup created at %s", backup_path)

        if temp_path is None:
            raise RuntimeError("Temporary output file was never created.")

        os.replace(temp_path, config.output_path)
        logger.info(
            (
                "Processing complete: inserted=%s, lines=%s, z_range=%.4f..%.4f, "
                "formula=%s, cycles=%s, randomness=%.3f, mix_range=%.4f..%.4f"
            ),
            mix_count,
            stats.total_lines,
            min_z,
            max_z,
            formula,
            cycles,
            randomness,
            min_mix_seen,
            max_mix_seen,
        )
        return ProcessSummary(
            min_z=min_z,
            max_z=max_z,
            mix_commands_inserted=mix_count,
            backup_path=backup_path,
            log_path=get_logger_file_path(logger),
            total_lines=stats.total_lines,
            formula=formula,
            cycles=cycles,
            randomness=randomness,
        )

    except Exception:
        logger.error("Processing failed:\n%s", traceback.format_exc())
        if temp_path and temp_path.exists():
            try:
                temp_path.unlink()
                logger.debug("Removed temporary file after failure: %s", temp_path)
            except OSError as cleanup_error:
                logger.warning("Could not remove temporary file %s: %s", temp_path, cleanup_error)
        raise


def format_formula_list() -> str:
    lines = ["Available formulas:"]
    for formula in FORMULA_CHOICES:
        lines.append(f"  {formula:12s} {FORMULA_DESCRIPTIONS[formula]}")
    return "\n".join(lines)


class GradientGUI:
    def __init__(self) -> None:
        if tk is None:
            raise RuntimeError("Tkinter is unavailable on this system.")

        self.root = tk.Tk()
        self.root.title(f"Cyclops Gradient Mixer v{SCRIPT_VERSION}")
        self.root.geometry("900x780")

        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.start_mix_var = tk.DoubleVar(value=0.0)
        self.end_mix_var = tk.DoubleVar(value=100.0)
        self.color1_var = tk.StringVar(value="#FF0000")
        self.color2_var = tk.StringVar(value="#00FF00")
        self.start_percent_var = tk.StringVar(value="0%")
        self.end_percent_var = tk.StringVar(value="100%")
        self.verbose_var = tk.BooleanVar(value=False)
        self.formula_var = tk.StringVar(value=DEFAULT_FORMULA)
        self.cycles_var = tk.IntVar(value=DEFAULT_CYCLES)
        self.formula_help_var = tk.StringVar(value=FORMULA_DESCRIPTIONS[DEFAULT_FORMULA])
        self.randomize_var = tk.BooleanVar(value=False)
        self.randomness_var = tk.DoubleVar(value=20.0)
        self.seed_var = tk.IntVar(value=DEFAULT_RANDOM_SEED)

        self.build_gui()
        self.root.mainloop()

    def build_gui(self) -> None:
        frame = ttk.Frame(self.root, padding="12")
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Input G-code:").grid(row=0, column=0, sticky="w", pady=2)
        ttk.Entry(frame, textvariable=self.input_var, width=68).grid(row=0, column=1, padx=5, sticky="ew")
        ttk.Button(frame, text="Browse", command=self.browse_input).grid(row=0, column=2)

        ttk.Label(frame, text="Output G-code (optional):").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(frame, textvariable=self.output_var, width=68).grid(row=1, column=1, padx=5, sticky="ew")
        ttk.Button(frame, text="Browse", command=self.browse_output).grid(row=1, column=2)

        ttk.Label(frame, text="Start Mix % Tool 1 (low Z):").grid(row=2, column=0, sticky="w")
        ttk.Scale(frame, from_=0, to=100, variable=self.start_mix_var, orient="horizontal").grid(
            row=2, column=1, sticky="ew", padx=5
        )
        ttk.Label(frame, textvariable=self.start_percent_var).grid(row=2, column=2)

        ttk.Label(frame, text="End Mix % Tool 1 (high Z):").grid(row=3, column=0, sticky="w")
        ttk.Scale(frame, from_=0, to=100, variable=self.end_mix_var, orient="horizontal").grid(
            row=3, column=1, sticky="ew", padx=5
        )
        ttk.Label(frame, textvariable=self.end_percent_var).grid(row=3, column=2)

        ttk.Label(frame, text="Formula preset:").grid(row=4, column=0, sticky="w", pady=(10, 2))
        formula_box = ttk.Combobox(
            frame,
            textvariable=self.formula_var,
            state="readonly",
            values=FORMULA_CHOICES,
            width=18,
        )
        formula_box.grid(row=4, column=1, sticky="w", padx=5)
        ttk.Label(frame, text="Cycles across full Z height:").grid(row=4, column=2, sticky="w")
        ttk.Spinbox(frame, from_=1, to=24, textvariable=self.cycles_var, width=6).grid(row=4, column=2, sticky="e")

        ttk.Label(
            frame,
            textvariable=self.formula_help_var,
            wraplength=840,
            justify="left",
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(2, 8))

        ttk.Checkbutton(frame, text="Add randomness", variable=self.randomize_var).grid(
            row=6, column=0, sticky="w", pady=(4, 2)
        )
        ttk.Label(frame, text="Randomness %:").grid(row=6, column=1, sticky="w")
        ttk.Scale(frame, from_=0, to=100, variable=self.randomness_var, orient="horizontal").grid(
            row=6, column=1, sticky="ew", padx=(110, 5)
        )
        ttk.Label(frame, text="Seed:").grid(row=6, column=2, sticky="w")
        ttk.Spinbox(frame, from_=0, to=999999, textvariable=self.seed_var, width=8).grid(row=6, column=2, sticky="e")

        ttk.Label(frame, text="Tool 0 preview color:").grid(row=7, column=0, sticky="w")
        ttk.Entry(frame, textvariable=self.color1_var, width=12).grid(row=7, column=1, sticky="w")
        ttk.Button(frame, text="Pick", command=lambda: self.pick_color(self.color1_var)).grid(row=7, column=2)

        ttk.Label(frame, text="Tool 1 preview color:").grid(row=8, column=0, sticky="w")
        ttk.Entry(frame, textvariable=self.color2_var, width=12).grid(row=8, column=1, sticky="w")
        ttk.Button(frame, text="Pick", command=lambda: self.pick_color(self.color2_var)).grid(row=8, column=2)

        ttk.Checkbutton(frame, text="Verbose console logging", variable=self.verbose_var).grid(
            row=9, column=0, columnspan=3, sticky="w", pady=(6, 2)
        )

        self.preview_canvas = tk.Canvas(frame, width=340, height=340, bg="white", highlightthickness=2, relief="sunken")
        self.preview_canvas.grid(row=10, column=0, columnspan=3, pady=12)

        ttk.Label(frame, text="CLI command preview:").grid(row=11, column=0, sticky="w")
        self.cli_text = tk.Text(frame, height=4, width=90)
        self.cli_text.grid(row=12, column=0, columnspan=3, pady=5, sticky="ew")
        ttk.Button(frame, text="Copy CLI Command", command=self.copy_cli).grid(row=13, column=1, pady=5)

        ttk.Button(frame, text="PROCESS G-CODE NOW", command=self.process_now).grid(row=14, column=1, pady=15)

        self.start_mix_var.trace_add("write", self.on_mix_change)
        self.end_mix_var.trace_add("write", self.on_mix_change)
        self.color1_var.trace_add("write", self.on_mix_change)
        self.color2_var.trace_add("write", self.on_mix_change)
        self.formula_var.trace_add("write", self.on_mix_change)
        self.cycles_var.trace_add("write", self.on_mix_change)
        self.randomize_var.trace_add("write", self.on_mix_change)
        self.randomness_var.trace_add("write", self.on_mix_change)
        self.seed_var.trace_add("write", self.on_mix_change)
        self.on_mix_change()

    def on_mix_change(self, *_args) -> None:
        self.start_percent_var.set(f"{self.start_mix_var.get():.0f}%")
        self.end_percent_var.set(f"{self.end_mix_var.get():.0f}%")

        formula = self.formula_var.get().strip().lower() or DEFAULT_FORMULA
        if formula in FORMULA_DESCRIPTIONS:
            self.formula_help_var.set(FORMULA_DESCRIPTIONS[formula])
        else:
            self.formula_help_var.set("Choose a valid formula preset.")

        self.update_preview()

    def current_randomness(self) -> float:
        return clamp(self.randomness_var.get() / 100.0, 0.0, 1.0) if self.randomize_var.get() else 0.0

    def browse_input(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("G-code", "*.gcode *.gco *.gc"), ("All Files", "*.*")])
        if path:
            self.input_var.set(path)

    def browse_output(self) -> None:
        path = filedialog.asksaveasfilename(defaultextension=".gcode", filetypes=[("G-code", "*.gcode"), ("All Files", "*.*")])
        if path:
            self.output_var.set(path)

    def pick_color(self, variable: "tk.StringVar") -> None:
        color = colorchooser.askcolor(title="Choose preview color")[1]
        if color:
            variable.set(color)

    def update_preview(self) -> None:
        self.preview_canvas.delete("all")
        width, height = 340, 340

        try:
            color1 = normalize_hex_color(self.color1_var.get())
            color2 = normalize_hex_color(self.color2_var.get())
            formula = validate_formula(self.formula_var.get())
            cycles = validate_cycles(int(self.cycles_var.get()))
            randomness = validate_randomness(self.current_randomness())
            seed = int(self.seed_var.get())
        except (ValueError, tk.TclError):
            self.preview_canvas.create_text(
                width // 2,
                height // 2,
                text="Enter valid colors, formula, and cycle count",
                fill="red",
                font=("Arial", 11, "bold"),
            )
            return

        start = clamp(self.start_mix_var.get() / 100.0, 0.0, 1.0)
        end = clamp(self.end_mix_var.get() / 100.0, 0.0, 1.0)
        points: list[tuple[float, float]] = []

        for row in range(height):
            t = row / (height - 1.0) if height > 1 else 0.5
            mix, _cycle_index, _local_progress, _waveform = calculate_mix(
                t,
                start,
                end,
                formula,
                cycles,
                randomness=randomness,
                seed=seed,
            )
            self.preview_canvas.create_line(0, row, width, row, fill=color_fader(color1, color2, mix))
            points.append((mix * (width - 1), row))

        for x, y in points:
            self.preview_canvas.create_rectangle(x, y, x + 1, y + 1, outline="", fill="black")

        start_preview, _, _, _ = calculate_mix(0.0, start, end, formula, cycles, randomness=randomness, seed=seed)
        end_preview, _, _, _ = calculate_mix(1.0, start, end, formula, cycles, randomness=randomness, seed=seed)

        self.preview_canvas.create_text(
            width // 2,
            16,
            text=f"HIGH Z: {end_preview * 100:.0f}% Tool 1",
            fill="black",
            font=("Arial", 10, "bold"),
        )
        self.preview_canvas.create_text(
            width // 2,
            height - 16,
            text=f"LOW Z: {start_preview * 100:.0f}% Tool 1",
            fill="black",
            font=("Arial", 10, "bold"),
        )
        self.preview_canvas.create_text(
            width // 2,
            height // 2,
            text=f"{formula} x {cycles}",
            fill="white",
            font=("Arial", 12, "bold"),
        )

    def copy_cli(self) -> None:
        try:
            start_mix = clamp(self.start_mix_var.get() / 100.0, 0.0, 1.0)
            end_mix = clamp(self.end_mix_var.get() / 100.0, 0.0, 1.0)
            formula = validate_formula(self.formula_var.get())
            cycles = validate_cycles(int(self.cycles_var.get()))
            randomness = validate_randomness(self.current_randomness())
            seed = int(self.seed_var.get())
            command = (
                f'"{sys.executable}" "{Path(sys.argv[0]).resolve()}" '
                f'--start-mix {start_mix:.3f} --end-mix {end_mix:.3f} '
                f'--formula {formula} --cycles {cycles}'
            )
            if randomness > 0.0:
                command += f" --randomness {randomness:.3f} --seed {seed}"
            if self.verbose_var.get():
                command += " --verbose"
            self.cli_text.delete("1.0", tk.END)
            self.cli_text.insert(tk.END, command)
            self.root.clipboard_clear()
            self.root.clipboard_append(command)
            messagebox.showinfo("Copied", "CLI command copied to clipboard.")
        except Exception as error:
            messagebox.showerror("Error", f"Could not generate CLI command:\n{error}")

    def process_now(self) -> None:
        input_value = self.input_var.get().strip()
        output_value = self.output_var.get().strip() or None

        try:
            input_path, output_path = resolve_paths(input_value, output_value)
            start_mix = validate_mix_ratio(self.start_mix_var.get() / 100.0, "start_mix")
            end_mix = validate_mix_ratio(self.end_mix_var.get() / 100.0, "end_mix")
            formula = validate_formula(self.formula_var.get())
            cycles = validate_cycles(int(self.cycles_var.get()))
            randomness = validate_randomness(self.current_randomness())
            seed = int(self.seed_var.get())
            log_path = choose_log_path(input_path, output_path, None)
            logger = setup_logging(log_path, verbose=self.verbose_var.get())

            summary = process_gcode(
                ProcessingConfig(
                    input_path=input_path,
                    output_path=output_path,
                    start_mix=start_mix,
                    end_mix=end_mix,
                    formula=formula,
                    cycles=cycles,
                    randomness=randomness,
                    seed=seed,
                    create_backup=True,
                ),
                logger,
            )
        except Exception as error:
            messagebox.showerror("Processing Failed", str(error))
            return

        backup_text = f"\nBackup: {summary.backup_path}" if summary.backup_path else ""
        messagebox.showinfo(
            "Success",
            (
                f"Inserted {summary.mix_commands_inserted} mix commands.\n"
                f"Formula: {summary.formula} | Cycles: {summary.cycles} | Randomness: {summary.randomness:.2f}\n"
                f"Z range: {summary.min_z:.3f} mm to {summary.max_z:.3f} mm\n"
                f"Log: {summary.log_path}{backup_text}"
            ),
        )


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cyclops / OrcaSlicer Z-gradient mixing post-process script")
    parser.add_argument("input_file", nargs="?", help="Input G-code file path")
    parser.add_argument("--output", help="Output G-code path; defaults to overwriting the input file")
    parser.add_argument("--start-mix", type=float, default=0.0, help="Starting Tool 1 mix ratio from 0.0 to 1.0")
    parser.add_argument("--end-mix", type=float, default=1.0, help="Ending Tool 1 mix ratio from 0.0 to 1.0")
    parser.add_argument(
        "--formula",
        default=DEFAULT_FORMULA,
        choices=FORMULA_CHOICES,
        help="Waveform preset used to map the mix over Z height",
    )
    parser.add_argument("--cycles", type=int, default=DEFAULT_CYCLES, help="How many times to repeat the formula over full height")
    parser.add_argument("--randomness", type=float, default=DEFAULT_RANDOMNESS, help="Add deterministic jitter from 0.0 to 1.0 on top of any formula")
    parser.add_argument("--seed", type=int, default=DEFAULT_RANDOM_SEED, help="Seed used for deterministic randomness")
    parser.add_argument("--list-formulas", action="store_true", help="Print available formulas and exit")
    parser.add_argument("--log-file", help="Optional explicit log file path")
    parser.add_argument("--no-backup", action="store_true", help="Do not create a .bak backup before replacing output")
    parser.add_argument("--dry-run", action="store_true", help="Analyze and log without writing output")
    parser.add_argument("--verbose", action="store_true", help="Show debug logging in the console")
    parser.add_argument("--gui", action="store_true", help="Force the GUI even if an input file is provided")
    parser.add_argument("--version", action="version", version=f"%(prog)s {SCRIPT_VERSION}")
    return parser


def main() -> int:
    parser = build_argument_parser()
    args = parser.parse_args()

    if args.list_formulas:
        print(format_formula_list())
        return 0

    if args.gui or (not args.input_file and tk is not None):
        if tk is None:
            print("Tkinter is unavailable, so the GUI cannot be launched.", file=sys.stderr)
            return 1
        GradientGUI()
        return 0

    if not args.input_file:
        parser.error("No input G-code provided.")

    try:
        input_path, output_path = resolve_paths(args.input_file, args.output)
        log_path = choose_log_path(input_path, output_path, args.log_file)
        logger = setup_logging(log_path, verbose=args.verbose)

        summary = process_gcode(
            ProcessingConfig(
                input_path=input_path,
                output_path=output_path,
                start_mix=args.start_mix,
                end_mix=args.end_mix,
                formula=args.formula,
                cycles=args.cycles,
                randomness=args.randomness,
                seed=args.seed,
                create_backup=not args.no_backup,
                dry_run=args.dry_run,
            ),
            logger,
        )
        print(
            f"Inserted {summary.mix_commands_inserted} mix commands "
            f"(Z range {summary.min_z:.3f} mm to {summary.max_z:.3f} mm, "
            f"formula {summary.formula}, cycles {summary.cycles}, randomness {summary.randomness:.2f})."
        )
        print(f"Debug log: {summary.log_path}")
        if summary.backup_path:
            print(f"Backup created: {summary.backup_path}")
        return 0

    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
