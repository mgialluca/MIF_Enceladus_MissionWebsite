"""
ctd_ph.py
=========
Real data for HIVE and WhiteWhale's CTD-pH instrument — the automatic
in-situ reading taken on every "Collect Sample" (see hive_collect_basic_
data_sample / whale_collect_basic_data_sample in main.py), which previously
just echoed the sample's own coordinates back (generate_placeholder_csv /
generate_placeholder_station_file).

Ported from the collaborator repo's ocean/ocean_config.py and
ocean_model.py (OceanModel.core()/.ctd()/.state()) as plain constants and a
single function — not a dependency on that package at runtime. That
repo's full model also needs a live Google Drive workbook and a
scipy/KDTree-backed terrain mesh for its "full M1/M2" dataset (every
instrument's concentration data); CTD-pH needs neither — T/Sal/pH/pressure
are pure functions of position, computed from a handful of per-parcel
constants, no workbook at all. See docs/firestore-schema-dronegame.md /
-tethergame.md for where this plugs in.

Reuses this project's OWN parcel_blend_weights() (sort_particles_flow_
cytometer.py) for the depth-ladder + vent/mound blend — same zone
boundaries and vent/mound geometry every other instrument already uses, so
a CTD-pH reading always agrees with what FC/Incubations/LCMS spectra would
say about the same point. See that module's own docstrings for how the
blend works (depth ladder; nearest-rock distance = chimney segment OR field
mound, whichever is closer).

Deliberately NOT ported: the collaborator model's extra "floor temperature"
correction (water within 10 m of ANY background seafloor rock — mound or
not — takes a locally-warmer floor temperature, decaying to Parcel 3's
temperature by 100 m). That effect needs the full terrain-noise mesh to
know where "any rock" is in general, not just the named vents/mounds this
project already models; the dominant, much larger effect (near-vent/mound
warming) is fully captured by the parcel blend above.
"""
import numpy as np

from sort_particles_flow_cytometer import parcel_blend_weights

# Per-parcel core values (ocean_config.py's PARCEL_CORE) — T in Celsius,
# salinity in psu, pH. Parcel 3 (deep ocean) isn't a real workbook parcel at
# all; it's defined as a 25% Parcel 4 / 75% Parcel 2 mix for every quantity,
# including temperature (ocean_config.py's PARCEL_3_P4_FRACTION/PARCEL_3_T —
# 19.1 C is that same 25% mix: 0.25*80 + 0.75*(-1.2) = 19.1).
_PARCEL_2 = {"T": -1.2, "Sal": 21.0, "pH": 9.3}
_PARCEL_4 = {"T": 80.0, "Sal": 22.0, "pH": 9.5}
_PARCEL_3_P4_FRACTION = 0.25

PARCEL_CORE = {
    0: {"T": -1.1, "Sal": 150.0, "pH": 9.1},   # brine
    1: {"T": -1.1, "Sal": 23.0, "pH": 9.1},     # ice-water interface
    2: _PARCEL_2,                               # bulk ocean
    3: {
        "T": 19.1,
        "Sal": _PARCEL_3_P4_FRACTION * _PARCEL_4["Sal"] + (1 - _PARCEL_3_P4_FRACTION) * _PARCEL_2["Sal"],
        "pH": _PARCEL_3_P4_FRACTION * _PARCEL_4["pH"] + (1 - _PARCEL_3_P4_FRACTION) * _PARCEL_2["pH"],
    },
    4: _PARCEL_4,                                # vent mound
}

# Pressure (bar) = ice overburden + water column (ocean_config.py's
# P_INTERFACE_BAR/RHO_WATER/G_ENCELADUS, unchanged — pure physics, not tied
# to any parcel boundary).
_P_INTERFACE_BAR = 5.29       # under ~5 km of ice; 5.3 bar at 10 m, 63 bar at 50 km
_RHO_WATER = 1020.0           # kg/m^3
_G_ENCELADUS = 0.113          # m/s^2


def ctd_point(x, y, z):
    """
    Real CTD-pH reading at (x, y, z) — metres, same convention as every
    other instrument in this project. Returns {pressureBar, temperatureC,
    salinityPsu, pH}, rounded to sensible instrument precision. Carries no
    parcel/zone identity at all — just like every other CTD-pH output,
    participants are meant to infer water-mass structure from the numbers
    themselves, not read it off a label.
    """
    weights = parcel_blend_weights(x, y, z)
    temperature_c = sum(w * PARCEL_CORE[idx]["T"] for idx, w in weights.items())
    salinity_psu = sum(w * PARCEL_CORE[idx]["Sal"] for idx, w in weights.items())
    ph = sum(w * PARCEL_CORE[idx]["pH"] for idx, w in weights.items())
    pressure_bar = _P_INTERFACE_BAR + _RHO_WATER * _G_ENCELADUS * z / 1e5

    return {
        "pressureBar": round(pressure_bar, 3),
        "temperatureC": round(temperature_c, 4),
        "salinityPsu": round(salinity_psu, 3),
        "pH": round(ph, 3),
    }
