"""
lcms_spectra.py
================
Per-spectrum generator for WhiteWhale's "LCMS spectra" instrument mode.
Reads from assets/LCMS_Spectra/ (dev source of truth), copied here to
functions/lcms_spectra_data/ for Cloud Functions to read at runtime — same
manual-sync pattern as functions/data_bounds/ and sort_particles_flow_
cytometer.py's own FlowCyt_Dev twin. Re-copy the two folders (Peptides/,
Lipids/) here whenever the source data changes.

Each of the two "work ups" (Peptides, Lipids) has 3 category pools — abiotic,
biotic, contaminant — each a folder of real signal spectra (plus a matching
noise spectrum per signal file, except Peptides' contaminant pool, which has
no signal counterpart at all and needs no blending). Lipids' biotic category
is further split into 4 real lipid subtypes (ladderane/bacterial/archaeol/
tetraether diethers, each its own signal+noise folder pair under
Lipids/signal|noise/lipids/) — see LIPID_BIOTIC_SUBTYPES. Generating one
spectrum:
  1. roll a category (abiotic/biotic/contaminant) from the parcel-dependent
     probabilities at the request's (x, y, z) — see _category_probabilities;
     for Lipids, if biotic is rolled but none of the request's selected size
     bins overlap ANY subtype's eligible range, re-roll excluding biotic
     (see _roll_category_for_request) rather than handing out a subtype
     anyway;
  2. for Lipids biotic, independently roll which of the eligible subtypes
     this particular spectrum gets (see eligible_lipid_subtypes) — a single
     award can mix different subtypes across its spectra;
  3. draw a signal file from that category's (or subtype's) pool, preferring
     one never used before this WhiteWhale session (see draw_filename/
     used_tracking, keyed per subtype for Lipids biotic);
  4. for Lipids (small pools, needs disguising repeats): perturb the
     precursor_mz/retention_time_min header fields and the mz/Rel. Abundance
     data columns of both the signal and its matched noise file, each
     independently, before blending;
  5. blend signal + noise (adapted from the user's own Mix_Spectra_Example/
     Mix_Spectra_with_Noise.py) at a noise ratio set by the particle count
     relevant to that category — cells for biotic, vesicles for abiotic/
     contaminant — except Peptides' contaminant pool, which has no noise
     pairing and is used as-is;
  6. build the output header: the signal file's own (possibly perturbed,
     redundant-field-stripped) header lines, plus a Total_Ion_Count line
     (calc_tic, same formula), plus a temporary DEV_Category line.

Position (x, y, z) classifies "biotic possible" exactly like every other
per-parcel model in this project — see sort_particles_flow_cytometer.
parcel_blend_weights().
"""
import os
import re

import numpy as np
import pandas as pd

from sort_particles_flow_cytometer import parcel_blend_weights

_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lcms_spectra_data")

# (workup, category) -> pool config. "particle_type" selects which particle
# count (cells vs vesicles) drives that category's noise ratio/TIC — cells
# for biotic (real biology), vesicles for abiotic/contaminant (non-living
# particulate), per explicit instruction. Peptides' contaminant pool has no
# noise pairing at all — the sampled Matrix file is used as-is, unperturbed,
# for both work ups' "no blend" case (only Peptides has one).
POOLS = {
    ("Peptides", "abiotic"): {
        "signal_dir": "Peptides/Vesicle_Signal_Spectra",
        "noise_dir": "Peptides/Vesicle_Noise_Spectra",
        "blend": True, "perturb": False, "particle_type": "vesicle",
    },
    ("Peptides", "biotic"): {
        "signal_dir": "Peptides/Peptides_Signal_Spectra",
        "noise_dir": "Peptides/Peptides_Noise_Spectra",
        "blend": True, "perturb": False, "particle_type": "cell",
    },
    ("Peptides", "contaminant"): {
        "signal_dir": "Peptides/Matrix_Noise_Spectra",
        "noise_dir": None,
        "blend": False, "perturb": False, "particle_type": "vesicle",
    },
    ("Lipids", "abiotic"): {
        "signal_dir": "Lipids/signal/dimers",
        "noise_dir": "Lipids/noise/dimers",
        "blend": True, "perturb": True, "particle_type": "vesicle",
    },
    ("Lipids", "contaminant"): {
        "signal_dir": "Lipids/signal/siloxanes",
        "noise_dir": "Lipids/noise/siloxanes",
        "blend": True, "perturb": True, "particle_type": "vesicle",
    },
    # Note: no ("Lipids", "biotic") entry — Lipids' biotic category is split
    # across 4 real lipid subtypes, each gated by which size bins were
    # selected for this request. See LIPID_BIOTIC_SUBTYPES/
    # eligible_lipid_subtypes() below and generate_spectrum().
}

# Lipids "biotic" category pools, one per real lipid subtype — each only
# eligible for a request whose selected size bins overlap AT LEAST ONE of
# its own "bins" (per explicit instruction: one bin in common is enough,
# not full coverage). Bin ids match TETHER_CONFIG.SIZE_BINS' website ids
# (lt0.5um, 0.5-1um, 1-5um, 5-10um) — "0.02-0.5 µm" in the source data's own
# naming is the same bucket as the site's "<0.5 µm" (lt0.5um), confirmed
# with the user. blend/perturb/particle_type match the old single
# Lipids-biotic pool exactly (small pools, needs disguising repeats, cell
# count drives the noise ratio).
LIPID_BIOTIC_SUBTYPES = {
    "ladderane_diethers": {
        "bins": frozenset({"0.5-1um", "1-5um", "5-10um"}),
        "signal_dir": "Lipids/signal/lipids/ladderane_diethers",
        "noise_dir": "Lipids/noise/lipids/ladderane_diethers",
    },
    "bacterial_diethers": {
        "bins": frozenset({"lt0.5um", "0.5-1um", "1-5um", "5-10um"}),
        "signal_dir": "Lipids/signal/lipids/bacterial_diethers",
        "noise_dir": "Lipids/noise/lipids/bacterial_diethers",
    },
    "archaeol_diethers": {
        "bins": frozenset({"lt0.5um", "0.5-1um", "1-5um", "5-10um"}),
        "signal_dir": "Lipids/signal/lipids/archaeol_diethers",
        "noise_dir": "Lipids/noise/lipids/archaeol_diethers",
    },
    "tetraethers": {
        "bins": frozenset({"0.5-1um", "5-10um"}),
        "signal_dir": "Lipids/signal/lipids/tetraethers",
        "noise_dir": "Lipids/noise/lipids/tetraethers",
    },
}
_LIPID_BIOTIC_PARTICLE_TYPE = "cell"


def eligible_lipid_subtypes(selected_bins):
    """Every lipid subtype whose own bins overlap AT LEAST ONE of
    selected_bins — e.g. selecting only "1-5um" makes ladderane, bacterial,
    AND archaeol all eligible (each covers 1-5um), but not tetraethers."""
    bins = set(selected_bins or [])
    return [name for name, cfg in LIPID_BIOTIC_SUBTYPES.items() if cfg["bins"] & bins]

# Lipids-only perturbation magnitudes (small pools need disguising on repeat
# use) — precursor mass and every product m/z by +/-3 ppm, every Rel.
# Abundance by +/-5%, retention time by +/-30 seconds.
_PPM_JITTER = 3e-6
_RELABUND_JITTER = 0.05
_RT_JITTER_MINUTES = 30.0 / 60.0

# Header fields that duplicate precursor_mz/precursor_charge and are dropped
# from the output (never present on the sparser Matrix contaminant header).
_STRIP_FIELD_PREFIXES = ("# isolation_mz=", "# precursor_neutral_mass=", "# precursor_mh=")

# Mix_Spectra_Example/Mix_Spectra_with_Noise.py's own calc_rate/calc_TIC
# constants, applied as-is per explicit instruction.
_NOISE_RATE_X, _NOISE_RATE_Y = -0.2, 1.9
_NOISE_RATE_MIN, _NOISE_RATE_MAX = 0.1, 0.9
_TIC_XTIC, _TIC_YTIC = 1.25, -3.25

_SCAN_RE = re.compile(r'^scan0*(\d+)_')


def _scan_number(filename):
    m = _SCAN_RE.match(filename)
    return int(m.group(1)) if m else None


def _pool_filenames(rel_dir):
    """Every real spectrum file in rel_dir — excludes READMEs, .fasta
    reference files, and the various '*key*.csv' bookkeeping files (scan ->
    source-sequence/noise-seed lookups meant for the data's own authors, not
    this sampler)."""
    full = os.path.join(_DATA_DIR, rel_dir)
    out = []
    for fname in os.listdir(full):
        if not fname.endswith(".csv"):
            continue
        if "key" in fname.lower():
            continue
        out.append(fname)
    return sorted(out)


def _matching_noise_file(signal_name, noise_dir):
    """The noise file sharing signal_name's leading scan number — every pool
    with a noise_dir has exactly one such match per signal file (verified
    against the real data: every signal/noise pair lines up 1:1)."""
    scan_num = _scan_number(signal_name)
    for fname in _pool_filenames(noise_dir):
        if _scan_number(fname) == scan_num:
            return fname
    raise ValueError(f"No matching noise file for {signal_name!r} in {noise_dir}")


def _read_data(rel_dir, filename):
    """mz/Rel. Abundance rows, skipping any '#' header block regardless of
    whether one is present (Peptides' noise files have none; Lipids' do, but
    it's never read for header purposes either way)."""
    path = os.path.join(_DATA_DIR, rel_dir, filename)
    return pd.read_csv(path, comment="#")


def _read_header_lines(rel_dir, filename):
    path = os.path.join(_DATA_DIR, rel_dir, filename)
    lines = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line.startswith("#"):
                break
            lines.append(line)
    return lines


def _strip_redundant_fields(lines):
    return [l for l in lines if not any(l.startswith(p) for p in _STRIP_FIELD_PREFIXES)]


def _perturb_header_fields(lines, rng):
    """Lipids only — jitters precursor_mz (+/-3ppm) and retention_time_min
    (+/-30s) in the signal file's own header lines. Every other header field
    (including anything from the noise file, never read for header purposes
    at all) is left untouched."""
    out = []
    for line in lines:
        if line.startswith("# precursor_mz="):
            val = float(line.split("=", 1)[1])
            new_val = val * (1 + rng.uniform(-_PPM_JITTER, _PPM_JITTER))
            out.append(f"# precursor_mz={new_val:.5f}")
        elif line.startswith("# retention_time_min="):
            val = float(line.split("=", 1)[1])
            new_val = max(0.0, val + rng.uniform(-_RT_JITTER_MINUTES, _RT_JITTER_MINUTES))
            out.append(f"# retention_time_min={new_val:.5f}")
        else:
            out.append(line)
    return out


def _perturb_rows(df, rng):
    """Lipids only — jitters every row's m/z (+/-3ppm) and Rel. Abundance
    (+/-5%) independently. Applied separately to the signal and noise
    DataFrames (two independent draws), per explicit instruction."""
    df = df.copy()
    ppm = rng.uniform(-_PPM_JITTER, _PPM_JITTER, size=len(df))
    df["mz"] = df["mz"] * (1 + ppm)
    pct = rng.uniform(-_RELABUND_JITTER, _RELABUND_JITTER, size=len(df))
    df["Rel. Abundance"] = df["Rel. Abundance"] * (1 + pct)
    return df


def _noise_fraction(n_particles):
    """calc_rate() from Mix_Spectra_with_Noise.py — a smaller real particle
    population means the spectrum is mostly noise. n_particles <= 0 (a
    legitimately empty bucket) falls into the same < 1e5 case as a real small
    population, never evaluating log10(0)."""
    if n_particles < 1e5:
        return _NOISE_RATE_MAX
    if n_particles > 1e9:
        return _NOISE_RATE_MIN
    return np.log10(n_particles) * _NOISE_RATE_X + _NOISE_RATE_Y


def _calc_tic(n_particles):
    """calc_TIC() from Mix_Spectra_with_Noise.py, unclamped, exactly as
    scripted."""
    n_particles = max(n_particles, 1)
    return 10 ** (np.log10(n_particles) * _TIC_XTIC + _TIC_YTIC)


def _blend(signal_df, noise_df, n_particles):
    """blend_spectra_with_noise() from Mix_Spectra_with_Noise.py: scale each
    side's Rel. Abundance by the noise ratio, concatenate, sort by m/z. No
    peak merging — a real m/z shared by both sides just appears twice."""
    noise_r = _noise_fraction(n_particles)
    spec_contrib = signal_df["Rel. Abundance"].to_numpy() * (1 - noise_r)
    noise_contrib = noise_df["Rel. Abundance"].to_numpy() * noise_r
    mz = np.concatenate([signal_df["mz"].to_numpy(), noise_df["mz"].to_numpy()])
    relabund = np.concatenate([spec_contrib, noise_contrib])
    order = np.argsort(mz)
    return mz[order], relabund[order]


def _category_probabilities(x, y, z):
    """Parcels 0/1/2 (and anything blended only among those, including the
    2-3 transition): 80% abiotic / 20% contaminant / 0% biotic — no hint of
    biology outside hydrothermal influence. Parcel 3, the 3-4 vent
    transition, or parcel 4: 40% abiotic / 40% biotic / 20% contaminant."""
    weights = parcel_blend_weights(x, y, z)
    biotic_possible = any(weights.get(idx, 0.0) > 0 for idx in (3, 4))
    if biotic_possible:
        return {"abiotic": 0.4, "biotic": 0.4, "contaminant": 0.2}
    return {"abiotic": 0.8, "biotic": 0.0, "contaminant": 0.2}


def _roll_category(rng, probabilities):
    categories = list(probabilities.keys())
    p = np.array([probabilities[c] for c in categories])
    return str(rng.choice(categories, p=p))


def _roll_category_for_request(rng, probabilities, workup, selected_bins):
    """Rolls a category, then — Lipids only — re-rolls away from "biotic" if
    the selected size bins don't overlap ANY lipid subtype's eligible range
    (e.g. a request combining only 10-20um/20-40um). Per explicit
    instruction, that should mean no biotic lipid spectrum at all for this
    draw, not "pick a subtype anyway" — so the remaining categories'
    probabilities are renormalized and rolled again, excluding biotic."""
    category = _roll_category(rng, probabilities)
    if workup == "Lipids" and category == "biotic" and not eligible_lipid_subtypes(selected_bins):
        reduced = {c: p for c, p in probabilities.items() if c != "biotic"}
        total = sum(reduced.values())
        if total <= 0:
            return category  # degenerate (only biotic had weight) — nothing to fall back to
        reduced = {c: p / total for c, p in reduced.items()}
        category = _roll_category(rng, reduced)
    return category


def draw_filename(rng, used_tracking, pool_key, all_filenames):
    """Picks a filename from all_filenames, preferring one not already in
    used_tracking[pool_key] (this WhiteWhale session's persistent per-pool
    usage list — see main.py's whale_generate_lcms_spectra). Once every
    filename in the pool has been used at least once, the tracking for that
    pool resets and repeats become possible again — expected and fine for
    the small Lipids pools (disguised by per-spectrum perturbation); for
    Peptides' much larger pools this reset should be rare in practice.
    Mutates used_tracking in place; callers persist it once per request."""
    used = set(used_tracking.get(pool_key, []))
    available = [f for f in all_filenames if f not in used]
    if not available:
        used = set()
        available = list(all_filenames)
    choice = str(rng.choice(available))
    used.add(choice)
    used_tracking[pool_key] = sorted(used)
    return choice


def generate_spectrum(workup, x, y, z, n_cells, n_vesicles, selected_bins, rng, used_tracking):
    """
    Generates one spectrum for the given workup ("Peptides" | "Lipids") at
    position (x, y, z), using n_cells/n_vesicles as the particle-count input
    for whichever category gets rolled. selected_bins (website size-bin
    ids, e.g. "lt0.5um"/"0.5-1um"/...) is only consulted for Lipids'
    biotic category — see eligible_lipid_subtypes() — and is otherwise
    unused (Peptides has no subtype concept).

    Returns (header_lines, mz, rel_abundance, category) — header_lines is the
    list of '#'-prefixed strings to prepend (on top of this project's own
    standard _build_file_header() block, added by the caller); mz/
    rel_abundance are parallel numpy arrays, sorted by mz; category is
    "abiotic" | "biotic" | "contaminant" (the roll outcome, for the request's
    own logging/the temporary DEV_Category header line).
    """
    probabilities = _category_probabilities(x, y, z)
    category = _roll_category_for_request(rng, probabilities, workup, selected_bins)

    subtype = None
    if workup == "Lipids" and category == "biotic":
        subtype = str(rng.choice(eligible_lipid_subtypes(selected_bins)))
        subtype_cfg = LIPID_BIOTIC_SUBTYPES[subtype]
        pool = {
            "signal_dir": subtype_cfg["signal_dir"],
            "noise_dir": subtype_cfg["noise_dir"],
            "blend": True, "perturb": True, "particle_type": _LIPID_BIOTIC_PARTICLE_TYPE,
        }
        pool_key = f"{workup}:{category}:{subtype}"
    else:
        pool = POOLS[(workup, category)]
        pool_key = f"{workup}:{category}"
    n_particles = n_cells if pool["particle_type"] == "cell" else n_vesicles

    signal_files = _pool_filenames(pool["signal_dir"])
    signal_name = draw_filename(rng, used_tracking, pool_key, signal_files)
    signal_df = _read_data(pool["signal_dir"], signal_name)
    header_lines = _strip_redundant_fields(_read_header_lines(pool["signal_dir"], signal_name))

    if pool["blend"]:
        noise_name = _matching_noise_file(signal_name, pool["noise_dir"])
        noise_df = _read_data(pool["noise_dir"], noise_name)
        if pool["perturb"]:
            header_lines = _perturb_header_fields(header_lines, rng)
            signal_df = _perturb_rows(signal_df, rng)
            noise_df = _perturb_rows(noise_df, rng)
        mz, relabund = _blend(signal_df, noise_df, n_particles)
    else:
        mz = signal_df["mz"].to_numpy()
        relabund = signal_df["Rel. Abundance"].to_numpy()

    tic = _calc_tic(n_particles)
    dev_category = category if subtype is None else f"{category} ({subtype})"
    header_lines = header_lines + [
        f"# Total_Ion_Count: {tic:.6g}",
        # TEMP (development/testing only) — remove this line before the real
        # workshop; participants must discover biotic/abiotic/contaminant
        # (and, for Lipids, which subtype) through the spectrum itself, not
        # a label in the header.
        f"# DEV_Category: {dev_category}",
    ]
    return header_lines, mz, relabund, category


def generate_n_spectra(workup, x, y, z, n_cells, n_vesicles, n_spectra, selected_bins, used_tracking, rng=None):
    """Generates n_spectra independent spectra (independent category AND,
    for Lipids biotic, independent subtype roll each) for one roulette
    award. used_tracking is mutated in place across all n_spectra draws;
    the caller persists it once after this returns."""
    if rng is None:
        rng = np.random.default_rng()
    return [
        generate_spectrum(workup, x, y, z, n_cells, n_vesicles, selected_bins, rng, used_tracking)
        for _ in range(n_spectra)
    ]
