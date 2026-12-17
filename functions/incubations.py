"""
incubations.py
================
Per-vial output generator for HIVE and WhiteWhale's Incubations carousel
(5 trays x 12 vials, 30 mL/vial). Reads example time-series from
assets/Incubations/ (dev source of truth), copied here to
functions/incubations_data/ for Cloud Functions to read at runtime — same
manual-sync pattern as functions/data_bounds/ and functions/lcms_spectra_data/.

Each vial is: a reagent (5 choices), a control type (positive/negative/
standard), a requested duration (<=72h) and temperature (0-100C). The
IncubationsAdmin role separately records a success/failure call per vial
(incubations_admin.html) — that call is always recorded as entered, but
several rules FORCE the effective outcome to "failed" regardless of what was
recorded (see effective_outcome()): a standard vial outside Parcel 3/4, a
standard vial at <20C or >80C, a WhiteWhale standard vial whose tray didn't
include all of the bottom 3 size buckets, and EVERY standard vial for
reagent "14C-L-glycine" (EXP4 — biologically inactive in every example file
provided; real data to come later, see _EXP4_PLACEHOLDER_NOTE).

Each reagent corresponds to one "EXPn" file family (n=1..5) in the example
data:
    14C-acetate    -> EXP1 (filenames say "OptB_CO2andCH4", not "acetate" —
                       confirmed with the user; standardize to the reagent
                       name in OUR output, the source CSVs are left as-is)
    14C-formate    -> EXP2
    14C-D-glycine  -> EXP3
    14C-L-glycine  -> EXP4 (always fails — see above)
    14C-DL-glycine -> EXP5

File categories per experiment (glob patterns, since Rep/version suffixes
vary): a real per-(Parcel, temperature-key) standard-sample curve (6 files:
Parcel 3/4 x 20/40/60C), one FixedTemp successful-positive-control curve, one
successful-negative-control curve, and two (Parcel 3/4) failed-negative-
-control curves. EXP4 is missing every negative-control file and has its
real standard-sample files named "FAILED_EXP4_..." instead of "EXP4_..."
(always representing the always-failed outcome) — see _EXP4_PLACEHOLDER_NOTE
for what happens when even that doesn't match.

Noise model (per the user's own Noise_Incubations_Example/
NoiseOptions_for_Incubations.py): one global multiplicative factor drawn
from a Gaussian (mean 0, std 20%) applied to the whole truncated curve
(dampen_within_factor), then an independent 10% chance per remaining
timepoint of zeroing that point's signal (added per explicit instruction,
not part of the original script).
"""
import glob
import os

import numpy as np
import pandas as pd

from sort_particles_flow_cytometer import parcel_blend_weights

_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "incubations_data")

REAGENTS = ["14C-formate", "14C-acetate", "14C-D-glycine", "14C-L-glycine", "14C-DL-glycine"]

# reagent -> EXPn file-family number.
_REAGENT_EXP_NUMBER = {
    "14C-acetate": 1,
    "14C-formate": 2,
    "14C-D-glycine": 3,
    "14C-L-glycine": 4,
    "14C-DL-glycine": 5,
}

# EXP4's real standard-sample files are missing a lot of the usual file
# family (no negative controls at all) because the real data isn't ready
# yet — the user's own words: "it is missing a lot of files, leave this as
# a placeholder for now". Any lookup that would need one of those missing
# files (a negative control, or a positive control reused as one on a
# failed roll) falls back to a clearly-marked placeholder instead of
# crashing or silently mis-mapping to another reagent's data.
_EXP4_PLACEHOLDER_NOTE = "Placeholder: real EXP4 (14C-L-glycine) data for this vial type is not available yet."

CONTROL_TYPES = ("positive", "negative", "standard")

MIN_TEMPERATURE_C = 0.0
MAX_TEMPERATURE_C = 100.0
MAX_DURATION_MINUTES = 72 * 60
VIAL_VOLUME_ML = 30.0
VIALS_PER_TRAY = 12
TRAYS_PER_CAROUSEL = 5

# WhiteWhale-only: a standard vial auto-fails unless the tray's chosen size
# buckets include at least these three (particle-bin names, not website ids).
STANDARD_REQUIRED_BINS = frozenset({"<0.5um", "0.5-1um", "1-5um"})

_DAMPEN_FACTOR_STD = 0.2
_ZERO_DROPOUT_FRACTION = 0.1


def _dominant_parcel(x, y, z):
    """3 or 4, whichever has the larger blend weight at (x, y, z); None if
    neither has any weight at all (i.e. not Parcel 3/4 adjacent whatsoever)."""
    weights = parcel_blend_weights(x, y, z)
    w3, w4 = weights.get(3, 0.0), weights.get(4, 0.0)
    if w3 <= 0.0 and w4 <= 0.0:
        return None
    return 4 if w4 >= w3 else 3


def _temp_regime_key(temperature_c):
    """20/40/60 (the filename-embedded temperature key for ColdSlow/Optimum/
    HotSlow) for a Standard vial's requested temperature, or None if it's an
    automatic temperature failure (<20C or >80C) — per explicit instruction,
    the filename-embedded number is a stylized lookup key, not meant to
    match the participant's real requested temperature literally."""
    if temperature_c < 20.0 or temperature_c > 80.0:
        return None
    if temperature_c < 55.0:
        return 20
    if temperature_c < 70.0:
        return 40
    return 60


def standard_vial_auto_fails(reagent, temperature_c, x, y, z, selected_particle_bins=None):
    """True if a Standard vial is forced to "failed" regardless of whatever
    IncubationsAdmin records — reagent is always-inactive (14C-L-glycine),
    the temperature is outside 20-80C, the position has no Parcel 3/4
    influence at all, or (WhiteWhale only, when selected_particle_bins is
    not None) the tray's chosen size buckets don't cover the bottom 3."""
    if reagent == "14C-L-glycine":
        return True
    if _temp_regime_key(temperature_c) is None:
        return True
    if _dominant_parcel(x, y, z) is None:
        return True
    if selected_particle_bins is not None and not STANDARD_REQUIRED_BINS.issubset(set(selected_particle_bins)):
        return True
    return False


def effective_outcome(control_type, recorded_outcome, reagent, temperature_c, x, y, z, selected_particle_bins=None):
    """The outcome that actually determines which file gets used —
    recorded_outcome ("success" | "failed") as entered by IncubationsAdmin,
    overridden to "failed" by the auto-fail rules above, but ONLY for
    Standard vials (control vials are synthetic/sterile and don't depend on
    location, temperature, or bucket selection at all)."""
    if control_type == "standard" and standard_vial_auto_fails(
        reagent, temperature_c, x, y, z, selected_particle_bins
    ):
        return "failed"
    return recorded_outcome


def _glob_one(pattern):
    matches = sorted(glob.glob(os.path.join(_DATA_DIR, pattern)))
    return matches[0] if matches else None


def _source_path(control_type, outcome, reagent, temperature_c, x, y, z):
    """Finds the single example CSV backing this vial's final shape, or
    None if that combination has no real data yet (currently only EXP4's
    missing negative-control files)."""
    exp_n = _REAGENT_EXP_NUMBER[reagent]

    if control_type == "positive" and outcome == "success":
        return _glob_one(f"EXP{exp_n}_SUCCESSFUL_POS_CONTROL_*_FixedTemp*.csv")

    if control_type == "negative" and outcome == "success":
        return _glob_one(f"EXP{exp_n}_SUCCESSFUL_NEG_CONTROL_UVsterilized*.csv")

    if control_type == "negative" and outcome == "failed":
        parcel = _dominant_parcel(x, y, z) or 3  # a failed-sterilization contamination signal still needs SOME parcel scale; default to the periphery if genuinely outside both
        return _glob_one(f"EXP{exp_n}_FAILED_NEG_CONTROL_UVfailure_Parcel{parcel}*.csv")

    # Both "positive, failed" and "standard, failed" reuse this reagent's own
    # successful-negative-control curve (flat baseline — "nothing happened"),
    # per explicit instruction. EXP4 has no such file (falls through to None).
    if outcome == "failed":
        return _glob_one(f"EXP{exp_n}_SUCCESSFUL_NEG_CONTROL_UVsterilized*.csv")

    # control_type == "standard" and outcome == "success" (only reachable for
    # reagent != 14C-L-glycine, since that one is always forced "failed").
    temp_key = _temp_regime_key(temperature_c)
    parcel = _dominant_parcel(x, y, z)
    return _glob_one(f"EXP{exp_n}_*Parcel{parcel}_{temp_key}C*.csv")


def _load_and_process(path, duration_minutes, rng):
    """Truncates to the requested duration, then applies both noise steps —
    one global +/-20%-Gaussian scale factor over the whole kept curve
    (dampen_within_factor), then an independent 10% chance per remaining
    timepoint of zeroing that point."""
    df = pd.read_csv(path, skiprows=1, names=["TimeHrs", "TimeMin", "SignalCpm"])
    df = df[df["TimeMin"] <= duration_minutes].reset_index(drop=True)

    factor = rng.normal(scale=_DAMPEN_FACTOR_STD)
    signal = df["SignalCpm"].to_numpy(dtype=float)
    signal = signal + signal * factor

    drop_mask = rng.random(len(signal)) < _ZERO_DROPOUT_FRACTION
    signal[drop_mask] = 0.0

    df["SignalCpm"] = signal
    return df


def generate_vial_output(control_type, recorded_outcome, reagent, temperature_c, duration_minutes,
                          x, y, z, selected_particle_bins=None, rng=None):
    """
    Generates one vial's result. Returns (outcome, dataframe_or_none,
    placeholder_note_or_none):
      - outcome: the EFFECTIVE "success"|"failed" outcome (see
        effective_outcome()) — may differ from recorded_outcome.
      - dataframe: columns TimeHrs/TimeMin/SignalCpm, truncated+noised, or
        None if no real source file exists for this combination yet.
      - placeholder_note: a short explanation string whenever dataframe is
        None (currently only possible for reagent "14C-L-glycine" missing
        negative-control data), else None.
    """
    if rng is None:
        rng = np.random.default_rng()

    outcome = effective_outcome(
        control_type, recorded_outcome, reagent, temperature_c, x, y, z, selected_particle_bins
    )
    path = _source_path(control_type, outcome, reagent, temperature_c, x, y, z)
    if path is None:
        return outcome, None, _EXP4_PLACEHOLDER_NOTE

    df = _load_and_process(path, duration_minutes, rng)
    return outcome, df, None
