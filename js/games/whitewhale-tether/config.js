// Configuration constants specific to WhiteWhale's tether-deployment game.
// Access to this game is controlled entirely by the unlock/relock system
// (Firestore missionState/unlocks doc) — there is no in-game time budget or clock.
//
// All timings are "raw" here — edit the numbers directly to retune the game.
// There is no debug fast-mode toggle for this game (unlike HIVE).

export const TETHER_CONFIG = {
  GROUP: "WhiteWhale",
  TETHER_GAME_ID: "deploy-tether",

  // --- True ocean depth (same as HIVE's TRUE_OCEAN_DEPTH_KM = 50) ---
  // Hidden from the player until the tether finishes deploying.
  OCEAN_DEPTH_M: 50000,

  // --- Seafloor scan (first tab, before any station work) ---
  // Starts the moment an admin unlocks this page (see admin.html), same
  // pattern as ORBITER_CONFIG. Left-to-right reveal of assets/seafloor/
  // scan.webp; the player can click to place the tether's x,y at any time,
  // even mid-reveal. real value TBD — 20s is a placeholder for now.
  SCAN_DURATION_SECONDS: 20,

  // --- Fleet ---
  STATION_COUNT: 4,

  // --- Timings (seconds) ---
  TETHER_DEPLOY_SECONDS: 20,          // tether -> sea floor
  STATION_TRAVEL_SECONDS_PER_KM: 1,   // travel time = (assignedDepthM / 1000) * this
  STATION_DEPLOYING_SECONDS: 10,      // "Deploying" phase once a station reaches its depth
  SAMPLE_COLLECT_SECONDS: 10,         // "Collecting Data" phase per Collect Sample press

  // --- Cloud Function (separate from HIVE's hive_collect_basic_data_sample) ---
  WHALE_COLLECT_BASIC_DATA_SAMPLE_URL:
    "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_collect_basic_data_sample",

  // --- Advanced data collection: flow cytometer wear/failure ---
  // Hidden from players — cumulative volume filtered per station, tracked on
  // each station's `cytometer` field. Below WEAR_START_L: "Operational"/green.
  // WEAR_START_L..FAIL_AT_L: "Service-worn"/orange, break chance ramps 0%->100%
  // linearly against the ENDING volume (current total + this request). At or
  // above FAIL_AT_L: guaranteed break.
  CYTOMETER_WEAR_START_L: 50,
  CYTOMETER_FAIL_AT_L: 100,
  MIN_FILTRATION_REQUEST_L: 0.001,  // 1 mL — the Flow Cytometer's fixed first pass
  MAX_FILTRATION_REQUEST_L: 10,     // single-request cap on the volume input

  // --- Timings: developer speed (edit these raw numbers before a workshop —
  // real values noted alongside, same "no debug toggle" pattern as the rest
  // of this game). ---
  // Every filtration run is two stages: a fixed-length Flow Cytometer pass on
  // the first 1 mL, then FACS on whatever's left (0 if exactly 1 mL was
  // requested — the stage still runs, just near-instantly).
  FLOW_CYTOMETER_SECONDS: 10,      // fixed, regardless of total requested volume
  FACS_SECONDS_PER_L: 0.5,         // real: 180 (3 min/L) — applies only to the volume AFTER the first 1 mL
  ANALYSIS_SECONDS: 10,            // real: per-instrument, see INSTRUMENT_ANALYSIS_MINUTES

  // Real per-instrument analysis minutes — not used yet (ANALYSIS_SECONDS above
  // is flat for now); kept here so switching to real per-instrument timing
  // later is a one-line change in startAnalysis() in advanced-station-engine.js.
  // "LCMS spectra" and "Incubations" aren't listed — neither runs through
  // the generic timed-analysis path at all (see their own dedicated flows).
  INSTRUMENT_ANALYSIS_MINUTES: {
    "ICP-MS": 4, "TC/TN Analyzer": 3, "LCMS": 5, "GCMS": 4,
    "GCMS Derivatized": 4, "FTIR Spectra": 2, "TOC/DOC Analyzer": 3, "IC": 3
  },

  // Seven selectable items in the Size Bin window: six particle bins plus
  // "Dissolved Water Fraction" — always available, never shows a count.
  // `id` is this website's own identifier (filename/attribute-safe — no "<").
  // `particleBin` is the literal key sort_particles_flow_cytometer.py uses in
  // its SIZE_BIN_NAMES / facsBinTotals — look counts up by THAT, not `id`.
  // Every bin but the first happens to share the same string for both, which
  // is exactly what let this one go unnoticed.
  SIZE_BINS: [
    { id: "lt0.5um", label: "<0.5 µm", particleBin: "<0.5um" },
    { id: "0.5-1um", label: "0.5 - 1 µm", particleBin: "0.5-1um" },
    { id: "1-5um", label: "1 - 5 µm", particleBin: "1-5um" },
    { id: "5-10um", label: "5 - 10 µm", particleBin: "5-10um" },
    { id: "10-20um", label: "10 - 20 µm", particleBin: "10-20um" },
    { id: "20-40um", label: "20 - 40 µm", particleBin: "20-40um" },
    { id: "dissolved", label: "Dissolved Water Fraction", particleBin: null }
  ],

  // Finalized instrument list. GCMS and LCMS are "family" buttons — selecting
  // either opens a Mode dropdown (see INSTRUMENT_MODES) rather than going
  // straight to analysis; every mode is really its own instrument on the
  // backend, with its own Cloud Function. Replaces the old placeholder list
  // (LCMSMS, XRD/XRF, EPR, GCMS, Incubations).
  INSTRUMENTS: ["ICP-MS", "TC/TN Analyzer", "LCMS", "GCMS", "FTIR Spectra", "TOC/DOC Analyzer", "IC", "Incubations"],

  // family button label -> its selectable modes. The mode string IS the
  // actual instrument identifier used everywhere downstream (filenames,
  // INSTRUMENT_FUNCTION_URLS lookup, Cloud Function routing) — selecting a
  // mode is exactly like selecting a different instrument. The first mode
  // in each list is what gets selected when the family button itself is
  // clicked, before a specific mode is chosen.
  INSTRUMENT_MODES: {
    "GCMS": ["GCMS", "GCMS Derivatized"],
    "LCMS": ["LCMS", "LCMS spectra"]
  },

  // "LCMS spectra" is the one instrument with a second dropdown — which real
  // spectra pool (functions/lcms_spectra_data/) to pull from. It also can't
  // be combined with "Dissolved Water Fraction" at all (blocked in both
  // selectSizeBin() and selectInstrument(), see advanced-station-engine.js).
  LCMS_SPECTRA_WORKUPS: ["Peptides", "Lipids"],

  // Delay between RouletteWench submitting a spin result and the earned
  // spectra actually being generated/uploaded (roulette-engine.js). 0 for
  // now; raise this for a real workshop if a physical walk-to-the-table
  // delay should be modeled instead of an instant one.
  ROULETTE_SPECTRA_UPLOAD_DELAY_SECONDS: 0,

  REAGENTS: ["14C-formate", "14C-acetate", "14C-D-glycine", "14C-L-glycine", "14C-DL-glycine"],

  // --- Incubations carousel (5 trays x 12 vials, 15 mL/vial) — see
  // advanced-station-engine.js. Every vial draws from the "Dissolved Water
  // Fraction" bucket — the CURRENT sample's total filtered volume, not a
  // specific particle size bin — but a Sample vial also needs the tray's
  // own chosen size buckets to include all of
  // INCUBATION_SAMPLE_REQUIRED_BINS, or it auto-fails regardless of what
  // IncubationsAdmin records. A tray is one single reagent for all 12
  // vials, and a reagent can only be used by one tray per station. Must
  // match incubations.py's constants by hand.
  INCUBATION_TRAYS_PER_CAROUSEL: 5,
  INCUBATION_VIALS_PER_TRAY: 12,
  INCUBATION_VIAL_VOLUME_ML: 15,
  // No upper bound on duration anymore — the source data plateaus by 72h
  // and anything past that just continues the plateau with jitter (see
  // incubations.py's _load_and_process). Kept here only for display.
  INCUBATION_SOURCE_DATA_MAX_MINUTES: 72 * 60,
  INCUBATION_MIN_TEMPERATURE_C: 0,
  INCUBATION_MAX_TEMPERATURE_C: 100,
  // value = what's stored/sent to the backend; label = what the
  // participant sees ("sample" stays an internal/filename-facing name
  // since it's not hidden info — only the outcome is hidden).
  INCUBATION_CONTROL_TYPES: [
    { value: "positive", label: "Positive Control" },
    { value: "negative", label: "Negative Control" },
    { value: "sample", label: "Sample" }
  ],
  INCUBATION_SAMPLE_REQUIRED_BINS: ["<0.5um", "0.5-1um", "1-5um"],
  // Lock duration = (the longest vial's requested minutes) x this ratio —
  // 0 for development; raise it for a real workshop once a real per-minute
  // scale is decided (see advanced-station-engine.js's submitIncubationTray()).
  INCUBATION_LOCK_SECONDS_PER_GAME_MINUTE: 0,

  FLOW_CYTOMETER_URL:
    "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_flow_cytometer_sample",
  FACS_URL:
    "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_facs_sample",
  GENERATE_LCMS_SPECTRA_URL:
    "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_generate_lcms_spectra",
  GENERATE_INCUBATION_TRAY_URL:
    "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_generate_incubation_tray",

  // One Cloud Function per instrument (every GCMS/LCMS mode included) — see
  // functions/main.py. "LCMS spectra" and "Incubations" have no entry here
  // — neither reaches finishAnalysis()'s generic instrument-URL lookup at
  // all (see advanced-station-engine.js's startLcmsSpectraRequest and
  // incubation-engine.js's submitTray); their own Cloud Function URLs are
  // GENERATE_LCMS_SPECTRA_URL / GENERATE_INCUBATION_TRAY_URL above.
  INSTRUMENT_FUNCTION_URLS: {
    "ICP-MS": "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_analyze_sample_icpms",
    "TC/TN Analyzer": "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_analyze_sample_tctn",
    "LCMS": "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_analyze_sample_lcms",
    "GCMS": "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_analyze_sample_gcms",
    "GCMS Derivatized": "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_analyze_sample_gcms_derivatized",
    "FTIR Spectra": "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_analyze_sample_ftir",
    "TOC/DOC Analyzer": "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_analyze_sample_tocdoc",
    "IC": "https://us-central1-enceladus-mission-simulation.cloudfunctions.net/whale_analyze_sample_ic"
  }
};

// Travel time (seconds) for a station heading to `depthM` metres below the ice.
export function stationTravelSeconds(depthM) {
  return (depthM / 1000) * TETHER_CONFIG.STATION_TRAVEL_SECONDS_PER_KM;
}

// FACS sorting time (seconds) for a given volume — the volume remaining
// after the Flow Cytometer's fixed first-1-mL pass.
export function facsSeconds(remainingVolumeL) {
  return remainingVolumeL * TETHER_CONFIG.FACS_SECONDS_PER_L;
}

/**
 * Linear break probability (0..1) for a filtration request, evaluated against
 * the ENDING cumulative volume (current total + this request) — so a request
 * that would push the total at/over CYTOMETER_FAIL_AT_L is a guaranteed break.
 */
export function cytometerBreakProbability(endingVolumeL) {
  const { CYTOMETER_WEAR_START_L, CYTOMETER_FAIL_AT_L } = TETHER_CONFIG;
  if (endingVolumeL <= CYTOMETER_WEAR_START_L) return 0;
  if (endingVolumeL >= CYTOMETER_FAIL_AT_L) return 1;
  return (endingVolumeL - CYTOMETER_WEAR_START_L) / (CYTOMETER_FAIL_AT_L - CYTOMETER_WEAR_START_L);
}

/** "operational" | "service_worn" for a non-broken cytometer at this cumulative volume. */
export function cytometerWearStatus(totalVolumeFilteredL) {
  return totalVolumeFilteredL >= TETHER_CONFIG.CYTOMETER_WEAR_START_L ? "service_worn" : "operational";
}

// Short "12s" / "2m" / "2m 5s" formatting for status-log time estimates.
export function formatDurationShort(totalSeconds) {
  const s = Math.round(totalSeconds);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return rem === 0 ? `${m}m` : `${m}m ${rem}s`;
}
