# Firestore Schema Reference

This is documentation only — Firestore is schemaless, so nothing here is
"installed" or uploaded. Collections/documents are created automatically
the first time code writes to them. This file exists purely so every
script touching these paths stays consistent.

## Path: groups/{groupName}/drones/{droneId}
groupName: "HIVE" | "WhiteWhale"
droneId: e.g. "HIVE-01" ... "HIVE-50"

Fields:
- status: "awaiting_command" | "in_route" | "collecting_sample" | "destroyed" | "docked_to_base"
- position: { x: <meters>, y: <meters>, z: <meters> }   // current true position
- sample: null | {
    volumeL: <number>,             // starts at SAMPLE_VOLUME_L (10), depletes as the base station analyzes it
    originPosition: { x, y, z },   // where the water was drawn from when "Return Sample" was pressed
    collectedAt: <epoch ms>
  }
  // Set by returnSample(); travels with the drone through its return trip and
  // while docked_to_base. Cleared (null) on cancel, destruction, or "Return to Ocean".
- hazardWarning: null | {
    active: true,
    issuedAt: <epoch ms>,
    impactAt: <epoch ms>,
    distanceBeforeImpactM: 5,
    hazardType: "floor" | "vent",
    hazardId: <string>,
    label: <string>,
    impactPoint: { x, y, z }
  }
- destructionPoint: { x, y, z } | null
- destruction: null | {
    cause: "floor" | "vent",
    hazardId: <string>,
    label: <string>,
    point: { x, y, z },
    destroyedAt: <epoch ms>,
    legScale: "km" | "m",
    commandId: <string>
  }
- commandQueue: [
    {
      commandId: <string>,          // unique, for cancel/edit targeting
      type: "collect" | "return_sample",  // return_sample: no collection dwell/upload on arrival; docks instead.
                                           // ALSO never subject to hazard/collision checks at all (see below) —
                                           // "if a drone can get to a location, it can get home."
      destination: { x, y, z },     // user-specified final target (meters); (0,0,0) for return_sample
      legs: [                       // 1-2 legs, from decomposeMove()
        {
          scale: "km" | "m",
          from: { x, y, z },
          to: { x, y, z },
          travelTimeSeconds: <number>,
          startedAt: <timestamp|null>,
          arrivalAt: <timestamp|null>,
          collision: null | {       // ALWAYS null for a return_sample command — hazard enrichment is
            type: "floor" | "vent", // skipped entirely for return legs (activateFrontCommand() in
            hazardId: <string>,     // drone-engine.js), not just "checked but never triggered"
            label: <string>,
            t: <0-1 segment fraction>,
            point: { x, y, z },
            distanceFromStartM: <number>
          },
          warningAt: null | {       // ALWAYS null for return_sample too — collisionTimeMs()/warningTimeMs()
            t: <0-1 segment fraction>,  // (hazards.js) both key off collision/warningAt being non-null, so
            distanceBeforeImpactM: 5,   // this alone is what makes tick() skip both the proximity warning
            point: { x, y, z }          // and the destruction check for these legs
          },
          warningIssued: <boolean|null>
        }
      ],
      currentLegIndex: 0,
      collectionEndsAt: <timestamp|null>   // set once final leg arrives
    }
  ]
- lastUpdated: <timestamp>

## Path: groups/{groupName}/boxVisits/{boxId}
boxId: "X{x}_Y{y}_Z{z}" (meters, e.g. "X7500_Y5000_Z39500")

Fields:
- visitCount: <number>   // used by Cloud Function to name files _V2, _V3, etc.

The in-situ data file this produces (`hive_collect_basic_data_sample`,
triggered automatically on arrival) is technically the CTD-pH instrument —
`_build_file_header(mission=group, instrument="CTD-pH", ...)` — same as
WhiteWhale's "Collect Sample" button before any filtering
(`whale_collect_basic_data_sample`, instrument="CTD-pH" there too). Real
data since 2026-12-28 — see `functions/ctd_ph.py`'s `ctd_point()` (ported
from the collaborator ocean-model repo's `OceanModel.core()`/`.ctd()`, but
as plain constants/a single function, no live workbook or terrain-mesh
dependency): pressure, temperature, salinity, and pH from the same
parcel/vent/mound blend every other instrument uses
(`sort_particles_flow_cytometer.parcel_blend_weights()`), no parcel/zone
identity revealed in the output.

## Path: groups/HIVE/baseStation/state
HIVE-only. Single shared doc — one physical base station for the whole group;
it can select/prep/analyze exactly one drone's sample at a time. Written by
`js/games/hive-drone-explorer/base-station-engine.js`.

Every sample is analyzed bulk — there is no pre-filtration step (removed; was
a 6-option filter-size select). Minimum volume for ANY instrument is 1 mL
(`MIN_ANALYSIS_VOLUME_L`); FC additionally has its own maximum of 1 mL
(`FC_MAX_VOLUME_L`) — both in `config.js`, mirrored by hand in
`functions/main.py`. Since both are 0.001 L, FC is effectively pinned to
exactly 1 mL. A "Notes" panel on the tab (`MISSION_CONFIG.BASE_STATION_NOTES`,
a plain string array rendered as a bullet list) documents constraints like
this one for players — add more strings there as they come up.

Fields:
- selectedDroneId: <string> | null
- volumeToAnalyzeL: <number> | null
- instrument: "ICP-MS" | "CE-LIF" | "GCMS" | "GCMS Derivatized" | "GCMS AAChirality"
            | "GC-BID" | "CRDS" | "IC" | "TOC/DOC Analyzer" | "Incubation" | "FC" | null
  // "GCMS"/"GCMS Derivatized"/"GCMS AAChirality" are GCMS's 3 selectable
  // modes (see MISSION_CONFIG.INSTRUMENT_MODES) — once a mode is chosen it
  // IS the instrument value; there's no separate "mode" field. The GCMS
  // button itself just selects the plain "GCMS" mode by default. Selecting
  // "Incubation" opens the carousel popup instead of the normal volume/
  // Analyze Sample flow — see incubationCarousel below.
- stationStatus: "standby" | "analyzing"
  // Submitting an Incubations tray does NOT set this to "analyzing" or
  // anything else — it never occupies the station at all (see
  // incubationCarousel below); the station goes right back to standby.
- currentRun: null | {
    type: "analysis",
    droneId, volumeToAnalyzeL, instrument,
    originPosition: { x, y, z },
    startedAt: <epoch ms>, endsAt: <epoch ms>
  }
- incubationCarousel: { trays: [ 5 × {
    status: "unused" | "locked" | "generating" | "complete",
    vials: [ 12 × null | {
      reagent: <string>,   // same for all 12 vials in a tray — a reagent can
                            // only be used by one tray per carousel
      controlType: "positive" | "negative" | "sample",
      temperatureC: <number>, durationMinutes: <number>,  // no upper limit
      outcome: null | "success" | "failed"   // set by IncubationsAdmin; the EFFECTIVE
                                              // outcome used to pick a file can still differ —
                                              // see incubations.py's effective_outcome(). A
                                              // recorded "failed" also means NO output file at
                                              // all for that vial, regardless of control type.
    } ],
    fundingDroneId: <string> | null,          // which drone's bladder funded this tray
    originPosition: { x, y, z } | null,       // captured from that drone's sample at submit time
    submittedAt: <epoch ms> | null,
    lockEndsAt: <epoch ms> | null,            // this tray's OWN independent timer — see
                                               // scheduleTrayTick; unrelated to currentRun/stationStatus
    timerElapsed: <boolean>,
    adminResolvedAt: <epoch ms> | null,       // set once every vial has a recorded outcome
    filesGenerated: <boolean>,
    results: null | [ { filename, driveFileId } | { filename, failed: true } ]
    // vials recorded "failed" by IncubationsAdmin are simply omitted from
    // results (no file, no entry) — not a "failed" upload.
  } ] }
  // 5 one-time-use trays (12 vials each, 15 mL/vial). Submitting a tray
  // debits the funding drone's bladder immediately but otherwise runs
  // entirely independently of stationStatus/currentRun, on its own
  // setTimeout (see base-station-engine.js's scheduleTrayTick) — see that
  // file's "Incubations carousel" section for the full submitIncubationTray/
  // resolveTray design (the two-trigger timer+admin resolution and why
  // claimTrayForGeneration must be a Firestore transaction). Persists
  // across sessions like the drones; only reset_group resets it. See
  // Phase1_ReleaseDrones.html's "Incubation Status" tab for the
  // participant-facing live list of in-flight/complete trays.
- statusLog: [ up to 20 × { message: <string>, at: <epoch ms>|null }, newest first ]
- lastUpdated: <epoch ms>

FC calls the same per-event science model WhiteWhale's Flow Cytometer uses
(`sort_particles_flow_cytometer.generate_parcel_data` / `player_visible_csv`),
at the drone's own `originPosition` (x, y, z) rather than a fixed station
location — so every HIVE Flow Cytometer file reflects wherever that
particular drone actually drew its sample. Output is a `.csv`
(`{droneId}_Analysis{N}_FC.csv`) with the same `#`-comment metadata header
(`_build_file_header(mission="HIVE", ...)`) WhiteWhale's files get.

Every other instrument (ICP-MS, CE-LIF, all 3 GCMS modes, GC-BID, IC,
TOC/DOC Analyzer) now reports REAL concentration data too, via
`instrument_concentrations.py` — see [[instrument-concentrations]] for the
full design (the per-parcel data-bounds spreadsheets, the parcel-blend
interpolation, bulk vs. particle formulas, unit/LOD handling). HIVE always
uses the bulk-water formula (no FACS step). CRDS and GCMS AAChirality stay
on the placeholder path (`_generate_analysis_file`, `.txt` output, no
header) — they're genuinely isotope-ratio/chirality-ratio instruments with
no concentration rows in the spreadsheet at all, not an oversight.
Incubation has its own carousel pipeline (above) instead of either path —
see `functions/incubations.py` and `hive_generate_incubation_tray`.

## Path: groups/HIVE/analysisSamples/{droneId}
HIVE-only. Atomic counter, one per drone, shared across all 11 instruments —
names analysis files `{droneId}_Analysis{N}_{Instrument}.txt` (`.csv` for FC).

Fields:
- sampleCount: <number>
