# Firestore Schema Reference — WhiteWhale Tether Game

Documentation only. Firestore is schemaless; these paths are created the first
time code writes to them. This file keeps every script touching them consistent.

Game code: `js/games/whitewhale-tether/` + `pages/WhiteWhale/Phase1_DeployTether.html` +
`pages/roulette.html` (RouletteWench) + `pages/incubations-admin.html` (IncubationsAdmin, shared with HIVE)
Cloud Functions: `whale_collect_basic_data_sample`, `whale_flow_cytometer_sample`, `whale_facs_sample`,
`whale_analyze_sample_{icpms,tctn,lcms,gcms,gcms_derivatized,ftir,tocdoc,ic}`,
`whale_generate_lcms_spectra`, `whale_generate_incubation_tray`, `reset_group` (WhiteWhale branch)

Every data file this game uploads (basic collection, Flow Cytometer, FACS, and
each instrument analysis) is prefixed with the same `#`-comment metadata
block: Mission, Instrument, X/Y/Z (m), Water Volume (mL), Sample Type
("bulk" | "size bin" | "dissolved"), and Method File (always the literal
string "method file" for now). See `_build_file_header()` in `functions/main.py`.
In-situ data collection — the "Collect Sample" button, before any
filtering — is technically the CTD-pH instrument (`instrument="CTD-pH"`),
same as HIVE's automatic on-arrival collection. Real data since
2026-12-28 — see `functions/ctd_ph.py` (and
docs/firestore-schema-dronegame.md's note on it for the full picture).
WhiteWhale's station x,y is the tether's own confirmed drop location
(`tetherX`/`tetherY` on the tether state doc below) — every Cloud Function
call reads it from there. It's chosen once, before anything else in this
game, on the "Seafloor Scan" tab (see that section below).

## Path: groups/WhiteWhale/tether/state

Single document holding all shared game state. Written by the client engine
(`tether-engine.js`) and initialized by `reset_group` / first `deployTether`.

Fields:
- scanStartedAt: <epoch ms> | null    // Seafloor Scan reveal timer start — see below
- tetherX: <meters> | null            // confirmed on the Seafloor Scan tab; null until then
- tetherY: <meters> | null
- tetherLocationConfirmedAt: <epoch ms> | null   // set once; irreversible short of a reset
- tetherStatus: "not_deployed" | "deploying" | "deployed"
- tetherDeployStartedAt: <epoch ms> | null
- tetherDeployedAt: <epoch ms> | null
- oceanDepthM: null  → real terrain depth at (tetherX, tetherY) once the tether
    reaches the floor (depthAt() in js/games/shared/seafloor-model.js) — NOT a
    flat 50000; varies with the chosen drop location
- depthsLocked: false | true          // true after "Set Station Depths" (irreversible)
- depthsSetAt: <epoch ms> | null
- stations: [ 4 × {
    id: "station-1" ... "station-4",
    label: "Station 1" ... "Station 4",
    assignedDepthM: <meters> | null,
    status: "awaiting_depth_assignment" | "en_route" | "deploying"
          | "standby" | "collecting_data",
    travelStartedAt: <epoch ms> | null,
    arrivalAt: <epoch ms> | null,        // travel = (assignedDepthM/1000) * STATION_TRAVEL_SECONDS_PER_KM
    deployingEndsAt: <epoch ms> | null,  // arrivalAt + STATION_DEPLOYING_SECONDS
    collectingEndsAt: <epoch ms> | null, // set while status === "collecting_data"
    lastCollection: null | {
      status: "success" | "error",
      filename: <string>,        // success
      driveFileId: <string>,     // success
      sampleNumber: <number>,    // success
      collectedAt: <epoch ms>,   // success
      errorMessage: <string>,    // error
      attemptedAt: <epoch ms>    // error
    },
    cytometer: {                 // advanced-data-collection hardware, persists across
      status: "operational" | "service_worn" | "broken",  // sessions; only touched by a
      totalVolumeFilteredL: <number>                       // filtration or an admin swap
    },
    incubationCarousel: { trays: [ 5 × {   // persists across sessions, same as cytometer —
      status: "unused" | "locked" | "generating" | "complete",   // one-time-use trays
      vials: [ 12 × null | {
        reagent: <string>,   // same for all 12 vials in a tray — a reagent can only be
                              // used by one tray per station
        controlType: "positive" | "negative" | "sample",
        temperatureC: <number>, durationMinutes: <number>,  // no upper limit
        outcome: null | "success" | "failed"   // set by IncubationsAdmin; the EFFECTIVE
                                                // outcome used to pick a file can still differ —
                                                // see incubations.py's effective_outcome(). A
                                                // recorded "failed" also means NO output file at
                                                // all for that vial, regardless of control type.
      } ],
      selectedParticleBins: [ <particleBin>, ... ],   // this tray's chosen size buckets — a
                                                       // Sample vial auto-fails unless this
                                                       // set covers <0.5um/0.5-1um/1-5um
      stationLabel, filtrationNumber, depthM, xM, yM,  // captured at submit time
      submittedAt: <epoch ms> | null,
      lockEndsAt: <epoch ms> | null,   // this tray's OWN independent timer — see
                                        // scheduleTrayTick; unrelated to advancedStation's
                                        // phase/currentRun, which is released immediately
                                        // on submit (see advancedStation/state below)
      timerElapsed: <boolean>,
      adminResolvedAt: <epoch ms> | null,   // set once every vial has a recorded outcome
      filesGenerated: <boolean>,
      results: null | [ { filename, driveFileId } | { filename, failed: true } ]
      // vials recorded "failed" by IncubationsAdmin are simply omitted from
      // results (no file, no entry) — not a "failed" upload.
    } ] }
  } ]
- lastUpdated: <epoch ms> (engine) or serverTimestamp (reset)

Cytometer status/break rules (hidden from players):
  - < CYTOMETER_WEAR_START_L (50) total filtered: "operational".
  - >= 50 and < CYTOMETER_FAIL_AT_L (100): "service_worn"; each new filtration
    request rolls a break chance, evaluated once at "Begin Filtration" against
    the ENDING volume (current total + this request), linear 0%→100% across
    the 50-100L range.
  - Ending volume >= 100: guaranteed break.
  - A broken cytometer never repairs itself — only an admin's
    `swapStationCytometers()` (admin.html) can move a functional one in.

Status flow per station:
  awaiting_depth_assignment
    → (Set Station Depths)        → en_route
    → (reaches assignedDepthM)    → deploying         (STATION_DEPLOYING_SECONDS)
    → (deploy finishes)           → standby
    → (Collect Sample pressed)    → collecting_data   (SAMPLE_COLLECT_SECONDS)
    → (collection finishes)       → standby   + triggers whale_collect_basic_data_sample upload

### Seafloor Scan tab (first page tab, before Basic Data Collection)

Every image in `assets/seafloor/` (including `scan.webp`) shares the same
terrain and vent catalogue as the HIVE drone's hazard model, so a click here
lands on the exact same (x, y) convention `depthAt()`/`hazardAt()` use.

- `scanStartedAt` is set the moment an admin unlocks the `deploy-tether`
  page (`startSeafloorScan()`, called from both `admin.html`'s unlock click
  — same pattern as `startOrbiterTimeline` — and defensively on every
  `catchUpTether()`, so a mid-session "Reset WhiteWhale" restarts the scan
  the next time anyone has the page open, with no separate unlock event to
  do it). Idempotent: a no-op once already set.
- The page renders `scan.webp` (the real multibeam-style render of the
  website's own seafloor terrain — see `enceladus_MIF/seafloor/
  plot_seafloor_multibeam.py`) behind a mask that shrinks left-to-right over
  `SCAN_DURATION_SECONDS`, via `scanProgress(tether, now)`. The player can
  click anywhere on the image at any time, even mid-reveal, to place a
  (non-persisted) red X; `confirmTetherLocation(x, y)` is the only thing
  that actually writes `tetherX`/`tetherY`/`tetherLocationConfirmedAt`, and
  only once — a second call throws.
- The "Basic Data Collection & Site Selection" tab (and `deployTether()`
  itself) stay disabled/rejected until `tetherLocationConfirmedAt` is set.

## Path: groups/WhiteWhale/stationSamples/{stationId}

stationId: "station-1" ... "station-4"

Fields:
- sampleCount: <number>   // atomic counter owned by whale_collect_basic_data_sample;
                          // names files StationN_Sample1.txt, _Sample2.txt, ...

## Path: groups/WhiteWhale/filtrationSamples/{stationId}

Fields:
- sampleCount: <number>   // atomic counter owned by whale_flow_cytometer_sample; one per
                          // station, claimed once per filtration run (shared by that run's
                          // Flow Cytometer file, FACS file, and every downstream analysis).
                          // Names StationN_FiltrationM_FlowCytometer.csv /
                          // StationN_FiltrationM_FACS.csv /
                          // StationN_FiltrationM_{sizeBins}_{Instrument}.txt

## Path: groups/WhiteWhale/advancedStation/state

Single shared doc — one "session" for the whole group; only one station can
hold the power lock at a time (Flow Cytometer pass, FACS sorting, or
analyzing). Written by `advanced-station-engine.js`, initialized by `reset_group`.

Fields:
- lockedStationId: <string> | null    // which station currently holds the lock
- phase: "idle" | "flow_cytometer" | "facs_sorting" | "awaiting_analysis" | "analyzing"
       | "awaiting_roulette"
  // No "incubation_running" — submitting an Incubations tray releases the
  // group lock immediately (same as finishing any other instrument), it
  // never holds "awaiting_analysis"/"idle" open for its own wait. See
  // submitIncubationTray() and tether/state's incubationCarousel above.
- requestedVolumeL: <number> | null   // this session's TOTAL requested filtration volume
- currentFiltrationNumber: <number> | null   // from whale_flow_cytometer_sample's response;
                                              // reused by the FACS call and every analysis call
- facsBinTotals: { [sizeBinId]: <number> } | null  // from whale_facs_sample; shown on the
                                                    // size-bin buttons once FACS finishes
- facsCellTotals: { [sizeBinId]: <number> } | null    // same draw as facsBinTotals, cells only —
- facsVesicleTotals: { [sizeBinId]: <number> } | null // vesicles only. Added for LCMS Spectra's
    // N-cells/N-vesicles input (see lcmsSpectraRequest below), which must derive from the exact
    // same draw already shown on the bin buttons, not a fresh/independent one. Both are the
    // cells-only / vesicles-only dicts sort_particles_flow_cytometer.uncapped_bin_totals() already
    // computes internally before summing into facsBinTotals — whale_facs_sample now returns (and
    // finishFacsSorting() now stores) all three from that one call, instead of discarding two of them.
- incubationVolumeUsedL: <number>  // litres already drawn from the Dissolved Water Fraction budget
    // (requestedVolumeL) by submitted Incubations trays this sample; resets to 0 on every new
    // filtration (Begin Filtration) and whenever the station fully releases, but NOT between two
    // analyses against the same live sample — see submitIncubationTray().
- sizeBinsUsed: [ <sizeBin id>, ... ]  // each of the 7 items may only be analyzed once per sample
- selectedSizeBins: [ <sizeBin id>, ... ]  // multi-select — combine several into one analysis
- selectedInstrument: "ICP-MS" | "TC/TN Analyzer" | "LCMS" | "LCMS spectra" | "GCMS"
                     | "GCMS Derivatized" | "TOC/DOC Analyzer" | "IC"
                     | "Incubations" | null
  // "LCMS"/"LCMS spectra" are LCMS's 2 modes, "GCMS"/"GCMS Derivatized" are
  // GCMS's 2 modes (see TETHER_CONFIG.INSTRUMENT_MODES) — once a mode is
  // chosen it IS the instrument value; there's no separate "mode" field.
  // Clicking the family button itself selects that family's plain mode.
- selectedWorkup: "Peptides" | "Lipids" | null  // only meaningful when instrument === "LCMS spectra"
- currentRun: null | {
    type: "flow_cytometer" | "facs_sorting" | "analysis",
    stationId, startedAt: <epoch ms>, endsAt: <epoch ms>,
    volumeL,                 // flow_cytometer / analysis runs
    sizeBins, instrument     // analysis runs only
  }
  // null (no timer at all) while phase === "awaiting_roulette" — that wait
  // is resolved by a human at the Roulette Table, not a clock. Incubations
  // never sets currentRun at all — its tray timer lives entirely in
  // tether/state's incubationCarousel.lockEndsAt, independent of this doc.
- statusLog: [ up to 20 × { message: <string>, at: <epoch ms>|null }, newest first ]
- lastUpdated: <epoch ms> (engine) or serverTimestamp (reset)

Phase flow:
  idle
    → (Begin Filtration, roll succeeds)        → flow_cytometer  (FLOW_CYTOMETER_SECONDS, fixed)
    → (FC finishes, upload fires)              → facs_sorting    ((volumeL - 1 mL) * FACS_SECONDS_PER_L)
    → (FACS finishes, upload fires)            → awaiting_analysis
    → (size bin(s) + instrument + Analyze, instrument !== "LCMS spectra") → analyzing  (ANALYSIS_SECONDS)
    → (analysis finishes, upload fires)        → awaiting_analysis (or idle if all 7 items used)
    → (size bin(s) + Work Up + Analyze, instrument === "LCMS spectra")   → awaiting_roulette (no timer)
    → (RouletteWench submits + upload delay elapses — see lcmsSpectraRequest below)
                                                → awaiting_analysis (or idle if all 7 items used)
    → (size bin(s) incl. bottom 3 + tray fully configured + Submit Tray, instrument === "Incubations")
                                                → awaiting_analysis (or idle if all 7 items used),
                                                   IMMEDIATELY — same as finishing any other
                                                   instrument. The tray itself keeps running
                                                   independently in the background on its own
                                                   timer (tether/state's incubationCarousel.
                                                   lockEndsAt; see scheduleTrayTick in
                                                   advanced-station-engine.js) and does NOT hold
                                                   this phase/lock open while it incubates — see
                                                   Phase1_DeployTether.html's "Incubation Status"
                                                   tab for the live list of in-flight trays.
    → (Eject Sample, only while awaiting_analysis) → idle

  A broken roll on "Begin Filtration" never enters "flow_cytometer" — the
  cytometer goes straight to "broken" and phase stays "idle" (filtration
  never happened). While phase !== "idle" (including "awaiting_roulette",
  which locks the whole group for its entire wait, by design), every
  station's basic "Collect Sample" is blocked too — there's only one
  tether's worth of power to go around. Cytometer wear is credited once, for
  the FULL requested volume, when the FACS stage finishes (Flow Cytometer
  and FACS count as the same instrument for wear purposes).

  "Dissolved Water Fraction" is one of the 7 selectable items in
  selectedSizeBins/sizeBinsUsed; it never appears in facsBinTotals (no
  particle count applies to it). It can't be selected at all (blocked in
  both `selectSizeBin()` and `selectInstrument()`) whenever "LCMS spectra"
  is the active instrument — unlike every other instrument, where it just
  floods out any other bucket selected alongside it, LCMS spectra needs a
  real per-bucket particle count and can't fall back to a bulk reading.

  Most instruments now report REAL concentration data
  (`instrument_concentrations.py` — see [[instrument-concentrations]] for
  the full design) instead of the old placeholder echo file. If "Dissolved
  Water Fraction" is anywhere in the selection, the analysis call uses the
  bulk-water formula over the dissolved column and floods out any other
  bucket selected alongside it (per explicit design decision — a mixed
  selection reports dissolved only, nothing combined). Otherwise it uses
  the particle formula over just the selected buckets, reading
  `facsBinTotals` as the exact particle counts — `finishAnalysis()` in
  `advanced-station-engine.js` sends the current `adv.facsBinTotals` along
  with every analysis request so the report stays self-consistent with the
  numbers already shown on the bin buttons. LCMS spectra and Incubations
  each have their own real generation pipeline (see below) instead of
  either path.

## Path: groups/WhiteWhale/lcmsSpectraRequest/state

At most one of these is ever pending at once — the group-wide lock in
`advancedStation/state` stays held for the whole roulette round-trip, so a
true multi-item queue was never needed. Written by
`advanced-station-engine.js`'s `startLcmsSpectraRequest()` (called from
`startAnalysis()` when `selectedInstrument === "LCMS spectra"`), then by
`roulette-engine.js` (RouletteWench's `submitRouletteResult()`), then
claimed (`status` -> "generating") and deleted by `roulette-engine.js`'s
`resolveRequest()`/`claimRequest()` once that spin's spectra (if any) have
been generated and uploaded.

Fields (all set once at creation by startLcmsSpectraRequest, except the
roulette-result fields below, null until RouletteWench submits):
- status: "pending" | "resolved_pending_upload" | "generating"
    // "generating" is a short-lived claim, not a steady state — see
    // claimRequest()'s docstring. With ROULETTE_SPECTRA_UPLOAD_DELAY_SECONDS
    // at 0, "resolved_pending_upload" reads as immediately due to ANY page
    // that calls catchUpRoulette() (the WhiteWhale dashboard tab, a reload
    // of RouletteWench's own page, a second device), not just the one that
    // submitted — claimRequest() runs the "resolved_pending_upload" ->
    // "generating" transition inside a Firestore transaction so only the
    // first caller actually proceeds to call whale_generate_lcms_spectra;
    // every other caller's transaction sees the already-changed status and
    // no-ops. Without this, two callers could independently generate and
    // upload a full, differently-randomized set of spectra under the same
    // filenames (the exact bug this was added to fix).
- stationId, stationLabel, filtrationNumber, depthM, xM, yM, volumeL, sizeBins: [ <sizeBin id>, ... ]
    // same shape/meaning as the matching fields in advancedStation/state at request time
- workup: "Peptides" | "Lipids"
- nCells, nVesicles: <number>  // summed over sizeBins from facsCellTotals/facsVesicleTotals —
    // see advancedStation/state's note on those fields for why this is the exact draw already
    // shown to the player, not a fresh one
- rouletteColor: "red" | "black" | null
- rouletteNumber: <number> | null
- nSpectra: <number> | null   // roulette rules (roulette-engine.js's spectraEarned()): red, or any
    // number <= 1 regardless of color, is 0 (instrument failed, request still consumed); black and
    // a number > 1 earns floor(number / 2)
- resolveAt: <epoch ms> | null  // set by submitRouletteResult() to
    // Date.now() + TETHER_CONFIG.ROULETTE_SPECTRA_UPLOAD_DELAY_SECONDS * 1000 (currently 0)
- requestedAt, lastUpdated: <epoch ms>

## Path: groups/WhiteWhale/lcmsSpectraUsage/state

Persistent, WhiteWhale-wide "already given out this session" filename
tracking for `functions/lcms_spectra.py`'s `draw_filename()` — one field per
(workup, category) pool, e.g. `"Peptides:biotic"`, keyed exactly as
`generate_spectrum()` builds `pool_key`. Lipids' biotic category has one
such field PER real lipid subtype instead of a single "Lipids:biotic" one —
`"Lipids:biotic:ladderane_diethers"`, `"Lipids:biotic:bacterial_diethers"`,
`"Lipids:biotic:archaeol_diethers"`, `"Lipids:biotic:tetraethers"` — since
each subtype is its own signal/noise folder pair (see LIPID_BIOTIC_SUBTYPES;
eligible subtypes for a request are whichever ones share at least one of its
selected size bins — e.g. selecting only "1-5um" makes ladderane/bacterial/
archaeol eligible but not tetraethers, which doesn't cover that bucket; a
biotic roll with NO eligible subtype at all re-rolls excluding biotic
instead). Each value is the list of signal filenames already handed out
from that pool; once every file in a pool has been used at least once, that
pool's list resets to empty so repeats become possible again (expected to
happen fast for the small Lipids pools — 8-72 files per subtype/category —
and rarely if ever for Peptides' much larger ones, by design). Read once and
written once per `whale_generate_lcms_spectra` call (not once per spectrum).
Wiped by `reset_group`'s WhiteWhale branch, same as every other per-session
counter.

## Notes / known limitations

- Timers are client-side (`setTimeout`). Transitions only advance while a tab
  is open; `catchUpTether()` / `catchUpAdvancedStation()` resolve elapsed time
  on load.
- Multiple open tabs each run their own timers. Transitions are status-gated so
  late ticks are harmless no-ops, but an upload call at the end of a phase
  (basic collection, filtration, or analysis) can fire once per open tab.
  Acceptable for a single shared workshop account. The same applies to the
  "Begin Filtration" break roll — it isn't wrapped in a Firestore transaction,
  so two near-simultaneous presses on different stations could race.
