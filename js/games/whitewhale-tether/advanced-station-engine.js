// Advanced-data-collection engine for WhiteWhale — one shared "session" doc
// for the whole group. Only one station can hold the power lock at a time
// (flow-cytometer pass, FACS sorting, or analyzing); every other advanced
// action AND every station's basic "Collect Sample" is blocked while it's
// held — there's only one tether's worth of power to go around.
//
// Firestore doc: groups/WhiteWhale/advancedStation/state
//
// Every filtration run is two stages: a fixed-length Flow Cytometer pass on
// the first 1 mL (the real per-event science model, uploaded and available
// in Drive as soon as that stage ends), then FACS on whatever volume is left
// (bin totals only — becomes the numbers shown on the size-bin buttons).
// Mirrors HIVE's base-station-engine.js otherwise: setup fields (size
// bins/instrument) persist immediately; "Analyze Sample" locks them
// into a currentRun and drives a client-side setTimeout, with catch-up on
// load. The tether doc owns each station's `cytometer` wear/status; this
// engine calls into tether-engine.js to read/mutate it.

import { db } from "../../firebase-init.js";
import {
  doc, getDoc, setDoc, onSnapshot
} from "https://www.gstatic.com/firebasejs/10.13.0/firebase-firestore.js";

import {
  TETHER_CONFIG, facsSeconds, cytometerBreakProbability, cytometerWearStatus, formatDurationShort
} from "./config.js";
import {
  getTetherSnapshot, updateStationCytometer, updateStationIncubationTray, claimIncubationTrayForGeneration,
  ensureStationIncubationCarousel
} from "./tether-engine.js";

const GROUP = "WhiteWhale";
const SIZE_BIN_LABELS = TETHER_CONFIG.SIZE_BINS.reduce((map, b) => {
  map[b.id] = b.label;
  return map;
}, {});
// Website size-bin id -> sort_particles_flow_cytometer-style bin name —
// same translation main.py's _WEBSITE_BIN_TO_PARTICLE_BIN does, needed here
// to sum facsCellTotals/facsVesicleTotals (keyed by particle-bin name) over
// selectedSizeBins (keyed by website id) for an LCMS Spectra request.
const SIZE_BIN_PARTICLE_KEY = TETHER_CONFIG.SIZE_BINS.reduce((map, b) => {
  map[b.id] = b.particleBin;
  return map;
}, {});

function advancedRef() {
  return doc(db, "groups", GROUP, "advancedStation", "state");
}

export async function getAdvanced() {
  const snap = await getDoc(advancedRef());
  return snap.exists() ? snap.data() : null;
}

async function saveAdvanced(patch) {
  await setDoc(advancedRef(), { ...patch, lastUpdated: Date.now() }, { merge: true });
}

function initialAdvancedState() {
  return {
    lockedStationId: null,
    // "idle" | "flow_cytometer" | "facs_sorting" | "awaiting_analysis" | "analyzing" | "awaiting_roulette"
    phase: "idle",
    requestedVolumeL: null,
    currentFiltrationNumber: null,
    facsBinTotals: null,       // { [particleBin]: count } — shown on the bin buttons once FACS finishes
    facsCellTotals: null,      // { [particleBin]: count } — same draw as facsBinTotals, cells only
    facsVesicleTotals: null,   // { [particleBin]: count } — same draw as facsBinTotals, vesicles only
    incubationVolumeUsedL: 0,  // litres already drawn from Dissolved Water Fraction by submitted incubation trays
    sizeBinsUsed: [],
    selectedSizeBins: [],      // multi-select: combine several bins into one analysis
    selectedInstrument: null,
    selectedWorkup: null,      // only meaningful when instrument === "LCMS spectra"
    currentRun: null,
    statusLog: []
  };
}

function appendLog(existingLog, message) {
  return [{ message, at: Date.now() }, ...(existingLog || [])].slice(0, 20);
}

function findStation(t, stationId) {
  return (t?.stations || []).find((s) => s.id === stationId) || null;
}

// ===================== Timer scheduling =====================

let scheduledTimer = null;

function scheduleTick(atTimestampMs) {
  if (scheduledTimer) { clearTimeout(scheduledTimer); scheduledTimer = null; }
  if (atTimestampMs == null) return;
  const delay = Math.max(0, atTimestampMs - Date.now());
  scheduledTimer = setTimeout(() => { tick().catch(console.error); }, delay);
}

// Incubation trays run independently of the single group-lock timer above
// — a tray's lock timer no longer holds the group lock at all (see
// submitIncubationTray's docstring), and several trays across several
// stations can be incubating at once, so each tray gets its own setTimeout
// keyed by `${stationId}:${trayIndex}` rather than sharing
// scheduledTimer/currentRun.
const trayTimers = new Map();

function scheduleTrayTick(stationId, trayIndex, atTimestampMs) {
  const key = `${stationId}:${trayIndex}`;
  const existing = trayTimers.get(key);
  if (existing) { clearTimeout(existing); trayTimers.delete(key); }
  if (atTimestampMs == null) return;
  const delay = Math.max(0, atTimestampMs - Date.now());
  trayTimers.set(key, setTimeout(() => {
    trayTimers.delete(key);
    markTrayTimerElapsed(stationId, trayIndex).catch(console.error);
  }, delay));
}

// ===================== Begin Filtration =====================

/**
 * Attempts to begin filtering `volumeL` litres of water at `stationId`.
 * The break-or-not outcome is resolved IMMEDIATELY, before any filtration
 * time passes: a broken roll marks the cytometer broken and returns without
 * claiming the lock (filtration never actually starts); a successful roll
 * claims the lock and starts the Flow Cytometer stage. Throws a player-facing
 * Error for any setup/validation problem (station not ready, already locked
 * elsewhere, bad volume, etc).
 */
export async function beginFiltration(stationId, volumeL) {
  const adv = await getAdvanced();
  if (adv && adv.phase !== "idle") {
    throw new Error("Advanced data collection is already in progress at another station.");
  }

  const t = await getTetherSnapshot();
  const station = findStation(t, stationId);
  if (!station) throw new Error(`${stationId} not found.`);
  if (station.status !== "standby") {
    throw new Error(`${station.label} is not ready for advanced data collection.`);
  }
  if (station.cytometer?.status === "broken") {
    throw new Error(`${station.label}'s flow cytometer is broken.`);
  }

  const volume = Number(volumeL);
  const { MIN_FILTRATION_REQUEST_L: MIN_L, MAX_FILTRATION_REQUEST_L: MAX_L } = TETHER_CONFIG;
  if (!(volume >= MIN_L) || volume > MAX_L) {
    throw new Error(`Enter a volume between ${MIN_L * 1000} mL and ${MAX_L} L.`);
  }

  const existingLog = adv?.statusLog || [];
  const currentTotal = station.cytometer?.totalVolumeFilteredL || 0;
  const endingVolume = currentTotal + volume;
  const broke = Math.random() < cytometerBreakProbability(endingVolume);

  if (broke) {
    await updateStationCytometer(stationId, { status: "broken" });
    await saveAdvanced({
      ...(adv ? {} : initialAdvancedState()),
      statusLog: appendLog(existingLog, `${station.label}'s flow cytometer has broken while attempting to filter ${volume} L.`)
    });
    return; // no lock claimed — filtration never actually started
  }

  const now = Date.now();
  const fcDurationSeconds = TETHER_CONFIG.FLOW_CYTOMETER_SECONDS;

  await saveAdvanced({
    lockedStationId: stationId,
    phase: "flow_cytometer",
    requestedVolumeL: volume,
    currentFiltrationNumber: null,
    facsBinTotals: null,
    facsCellTotals: null,
    facsVesicleTotals: null,
    incubationVolumeUsedL: 0,
    sizeBinsUsed: [],
    selectedSizeBins: [],
    selectedInstrument: null,
    selectedWorkup: null,
    currentRun: {
      type: "flow_cytometer",
      stationId,
      volumeL: volume,
      startedAt: now,
      endsAt: now + fcDurationSeconds * 1000
    },
    statusLog: appendLog(
      existingLog,
      `Filtering ${volume} L of Water from ${station.label} — sorting first 1 mL through Flow Cytometer. ` +
      `Time for sample analysis: ${formatDurationShort(fcDurationSeconds)}`
    )
  });
  scheduleTick(now + fcDurationSeconds * 1000);
}

// ===================== Size bin / instrument setup =====================
// All no-ops outside "awaiting_analysis" — nothing to configure while
// filtering, analyzing, or idle.

/**
 * Toggles one size bin (or "dissolved") in the multi-select set.
 * "dissolved" can't be combined with (or used solo under) "LCMS spectra" or
 * "Incubations" — LCMS spectra needs a per-bucket particle count instead of
 * a bulk reading, and Incubations draws its water from the Dissolved Water
 * Fraction budget automatically (see submitIncubationTray) rather than it
 * being a selectable size bucket at all. Both are blocked outright rather
 * than just flooding the result the way "dissolved" does for every other
 * instrument.
 */
export async function selectSizeBin(binId) {
  const adv = await getAdvanced();
  if (!adv || adv.phase !== "awaiting_analysis") return;
  if ((adv.sizeBinsUsed || []).includes(binId)) return;
  if (binId === "dissolved" && (adv.selectedInstrument === "LCMS spectra" || adv.selectedInstrument === "Incubations")) {
    return;
  }

  const selected = adv.selectedSizeBins || [];
  const nextSelected = selected.includes(binId)
    ? selected.filter((b) => b !== binId)
    : [...selected, binId];
  await saveAdvanced({ selectedSizeBins: nextSelected });
}

export async function selectInstrument(instrument) {
  const adv = await getAdvanced();
  if (!adv || adv.phase !== "awaiting_analysis") return;
  const patch = { selectedInstrument: instrument };
  if (instrument !== "LCMS spectra") {
    patch.selectedWorkup = null;
  }
  if (instrument === "LCMS spectra" || instrument === "Incubations") {
    // Both drop "dissolved" from the current selection if it was already
    // chosen under a different instrument.
    const selected = adv.selectedSizeBins || [];
    if (selected.includes("dissolved")) {
      patch.selectedSizeBins = selected.filter((b) => b !== "dissolved");
    }
  }
  await saveAdvanced(patch);
}

/** Only meaningful when selectedInstrument === "LCMS spectra" — which real
 * spectra pool (functions/lcms_spectra_data/) the request will draw from. */
export async function selectWorkup(workup) {
  const adv = await getAdvanced();
  if (!adv || adv.phase !== "awaiting_analysis") return;
  await saveAdvanced({ selectedWorkup: workup });
}

// ===================== Analyze Sample =====================

function lcmsSpectraRequestRef() {
  return doc(db, "groups", GROUP, "lcmsSpectraRequest", "state");
}

/** LCMS spectra's "Analyze Sample" doesn't run on a timer at all — it queues
 * a pending request for the physical Roulette Table (roulette-engine.js
 * owns everything from here: RouletteWench's submission, the upload delay,
 * and finally releasing/continuing the station via releaseOrContinueStation
 * below) and tells the player to go spin. The lock stays held the whole
 * time; nothing else about this station or the group-wide advanced tab can
 * proceed until that resolves. */
async function startLcmsSpectraRequest(adv, selectedBins, station) {
  if (!adv.selectedWorkup) throw new Error("Select Peptides or Lipids Work Up.");
  if (selectedBins.includes("dissolved")) {
    throw new Error("LCMS spectra can't use Dissolved Water Fraction.");
  }

  const particleBins = selectedBins.map((b) => SIZE_BIN_PARTICLE_KEY[b]).filter(Boolean);
  const nCells = particleBins.reduce((sum, b) => sum + (adv.facsCellTotals?.[b] || 0), 0);
  const nVesicles = particleBins.reduce((sum, b) => sum + (adv.facsVesicleTotals?.[b] || 0), 0);

  const t = await getTetherSnapshot();

  await setDoc(lcmsSpectraRequestRef(), {
    status: "pending",
    stationId: adv.lockedStationId,
    stationLabel: station?.label,
    filtrationNumber: adv.currentFiltrationNumber,
    depthM: station?.assignedDepthM,
    xM: t?.tetherX,
    yM: t?.tetherY,
    volumeL: adv.requestedVolumeL,
    sizeBins: selectedBins,
    workup: adv.selectedWorkup,
    nCells,
    nVesicles,
    rouletteColor: null,
    rouletteNumber: null,
    nSpectra: null,
    resolveAt: null,
    requestedAt: Date.now(),
    lastUpdated: Date.now()
  });

  const sizeBinsUsed = [...new Set([...(adv.sizeBinsUsed || []), ...selectedBins])];
  await saveAdvanced({
    phase: "awaiting_roulette",
    sizeBinsUsed,
    selectedSizeBins: [],
    selectedInstrument: null,
    selectedWorkup: null,
    currentRun: null,
    statusLog: appendLog(
      adv.statusLog,
      `LCMS spectra sample (${adv.selectedWorkup} Work Up) queued — proceed to the Roulette Table.`
    )
  });
}

export async function startAnalysis() {
  const adv = await getAdvanced();
  if (!adv || adv.phase !== "awaiting_analysis") {
    throw new Error("No filtered sample is ready for analysis.");
  }
  const selectedBins = adv.selectedSizeBins || [];
  if (selectedBins.length === 0) throw new Error("Select at least one size bin.");
  const usedSet = new Set(adv.sizeBinsUsed || []);
  if (selectedBins.some((b) => usedSet.has(b))) {
    throw new Error("One of the selected bins has already been analyzed for this sample.");
  }
  if (!adv.selectedInstrument) throw new Error("Select an instrument.");

  const t = await getTetherSnapshot();
  const station = findStation(t, adv.lockedStationId);
  if (!station) throw new Error("Station not found.");

  if (adv.selectedInstrument === "LCMS spectra") {
    await startLcmsSpectraRequest(adv, selectedBins, station);
    return;
  }
  if (adv.selectedInstrument === "Incubations") {
    throw new Error("Open the Incubations carousel and submit a tray instead of Analyze Sample.");
  }

  const now = Date.now();
  const durationSeconds = TETHER_CONFIG.ANALYSIS_SECONDS;
  const binLabels = selectedBins.map((b) => SIZE_BIN_LABELS[b] || b).join(", ");
  const binWord = selectedBins.length > 1 ? "Size Bins" : "Size Bin";

  await saveAdvanced({
    phase: "analyzing",
    currentRun: {
      type: "analysis",
      stationId: adv.lockedStationId,
      sizeBins: selectedBins,
      instrument: adv.selectedInstrument,
      volumeL: adv.requestedVolumeL,
      startedAt: now,
      endsAt: now + durationSeconds * 1000
    },
    statusLog: appendLog(
      adv.statusLog,
      `Analyzing ${binLabels} ${binWord} with ${adv.selectedInstrument} Instrument. Time for sample analysis: ${formatDurationShort(durationSeconds)}`
    )
  });
  scheduleTick(now + durationSeconds * 1000);
}

// ===================== Eject Sample =====================

/**
 * Releases the currently locked station, discarding any not-yet-analyzed
 * size bins, and frees the whole group's advanced tab + basic data
 * collection back up. Only valid while awaiting a fresh analysis request
 * (not mid-filtration or mid-analysis). The confirmation dialog lives in the
 * UI layer, not here.
 */
export async function ejectSample() {
  const adv = await getAdvanced();
  if (!adv || adv.phase !== "awaiting_analysis") return;

  const t = await getTetherSnapshot();
  const station = findStation(t, adv.lockedStationId);
  const label = station?.label || adv.lockedStationId;

  await saveAdvanced({
    lockedStationId: null,
    phase: "idle",
    requestedVolumeL: null,
    currentFiltrationNumber: null,
    facsBinTotals: null,
    facsCellTotals: null,
    facsVesicleTotals: null,
    incubationVolumeUsedL: 0,
    sizeBinsUsed: [],
    selectedSizeBins: [],
    selectedInstrument: null,
    selectedWorkup: null,
    currentRun: null,
    statusLog: appendLog(adv.statusLog, `${label} ejected. Returning to standby.`)
  });
}

// ===================== Tick: completes each stage in turn =====================

async function tick() {
  const adv = await getAdvanced();
  if (!adv || !adv.currentRun) return;

  const now = Date.now();
  if (now < adv.currentRun.endsAt) {
    scheduleTick(adv.currentRun.endsAt);
    return;
  }

  const run = adv.currentRun;
  const t = await getTetherSnapshot();
  const station = findStation(t, run.stationId);

  if (run.type === "flow_cytometer") {
    await finishFlowCytometer(adv, run, station, t);
    return;
  }
  if (run.type === "facs_sorting") {
    await finishFacsSorting(adv, run, station, t);
    return;
  }
  await finishAnalysis(adv, run, station, t);
}

async function finishFlowCytometer(adv, run, station, t) {
  let log = adv.statusLog || [];
  let filtrationNumber = null;

  try {
    const response = await fetch(TETHER_CONFIG.FLOW_CYTOMETER_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        group: GROUP,
        stationId: run.stationId,
        stationLabel: station?.label,
        depthM: station?.assignedDepthM,
        xM: t?.tetherX,
        yM: t?.tetherY
      })
    });
    const rawResponse = await response.text();
    if (!response.ok) throw new Error(`Cloud Function HTTP ${response.status}: ${rawResponse.slice(0, 200)}`);
    const result = JSON.parse(rawResponse);
    filtrationNumber = result.filtrationNumber;
    log = appendLog(log, `Flow Cytometer data available, see file ${result.filename}`);
  } catch (err) {
    console.error(`Flow Cytometer upload failed for ${GROUP}/${run.stationId}`, err);
    log = appendLog(log, `Flow Cytometer data upload failed for ${station?.label || run.stationId}: ${err.message}`);
  }

  // The Flow Cytometer only ever handles the first 1 mL — whatever's left of
  // the requested volume goes through FACS next (0 if exactly 1 mL was
  // requested; that stage still runs, just near-instantly).
  const remainingL = Math.max(0, run.volumeL - TETHER_CONFIG.MIN_FILTRATION_REQUEST_L);
  const now = Date.now();
  const facsDurationSeconds = facsSeconds(remainingL);

  await saveAdvanced({
    phase: "facs_sorting",
    currentFiltrationNumber: filtrationNumber,
    currentRun: {
      type: "facs_sorting",
      stationId: run.stationId,
      startedAt: now,
      endsAt: now + facsDurationSeconds * 1000
    },
    statusLog: appendLog(
      log,
      `Sorting remaining ${remainingL.toFixed(3)} L through FACS. Time for sample analysis: ${formatDurationShort(facsDurationSeconds)}`
    )
  });
  scheduleTick(now + facsDurationSeconds * 1000);
}

async function finishFacsSorting(adv, run, station, t) {
  let log = adv.statusLog || [];
  let binTotals = null;
  let cellBinTotals = null;
  let vesicleBinTotals = null;

  try {
    const response = await fetch(TETHER_CONFIG.FACS_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        group: GROUP,
        stationId: run.stationId,
        stationLabel: station?.label,
        filtrationNumber: adv.currentFiltrationNumber,
        totalVolumeMl: adv.requestedVolumeL * 1000,
        depthM: station?.assignedDepthM,
        xM: t?.tetherX,
        yM: t?.tetherY
      })
    });
    const rawResponse = await response.text();
    if (!response.ok) throw new Error(`Cloud Function HTTP ${response.status}: ${rawResponse.slice(0, 200)}`);
    const result = JSON.parse(rawResponse);
    binTotals = result.binTotals;
    cellBinTotals = result.cellBinTotals;
    vesicleBinTotals = result.vesicleBinTotals;
    log = appendLog(log, `FACS sorting complete, see file ${result.filename}`);
  } catch (err) {
    console.error(`FACS upload failed for ${GROUP}/${run.stationId}`, err);
    log = appendLog(log, `FACS data upload failed for ${station?.label || run.stationId}: ${err.message}`);
  }
  log = appendLog(log, "Filtration complete, awaiting sample analysis request");

  // The water was physically filtered regardless of upload success — credit
  // the FULL requested volume toward cytometer wear either way. Flow
  // Cytometer and FACS are two modes of the same instrument, so this is the
  // one place the whole run's volume gets credited.
  const currentTotal = station?.cytometer?.totalVolumeFilteredL || 0;
  const newTotal = currentTotal + (adv.requestedVolumeL || 0);
  await updateStationCytometer(run.stationId, {
    totalVolumeFilteredL: newTotal,
    status: cytometerWearStatus(newTotal)
  });

  await saveAdvanced({
    phase: "awaiting_analysis",
    facsBinTotals: binTotals,
    facsCellTotals: cellBinTotals,
    facsVesicleTotals: vesicleBinTotals,
    currentRun: null,
    statusLog: log
  });
}

async function finishAnalysis(adv, run, station, t) {
  let log = adv.statusLog || [];
  try {
    const url = TETHER_CONFIG.INSTRUMENT_FUNCTION_URLS[run.instrument];
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        group: GROUP,
        stationId: run.stationId,
        stationLabel: station?.label,
        filtrationNumber: adv.currentFiltrationNumber,
        sizeBins: run.sizeBins,
        volumeL: run.volumeL,
        depthM: station?.assignedDepthM,
        xM: t?.tetherX,
        yM: t?.tetherY,
        // The REAL FACS-sorted per-bucket counts — concentration
        // instruments must report against these exact numbers, not
        // recompute their own, so the sample stays self-consistent with
        // what the bin buttons already showed the player.
        facsBinTotals: adv.facsBinTotals
      })
    });
    const rawResponse = await response.text();
    if (!response.ok) throw new Error(`Cloud Function HTTP ${response.status}: ${rawResponse.slice(0, 200)}`);
    const result = JSON.parse(rawResponse);
    log = appendLog(log, `Analysis Complete, see file ${result.filename}`);
  } catch (err) {
    console.error(`Analysis failed for ${GROUP}/${run.stationId}`, err);
    log = appendLog(log, `Analysis failed for ${station?.label || run.stationId}: ${err.message}`);
  }

  const sizeBinsUsed = [...new Set([...(adv.sizeBinsUsed || []), ...run.sizeBins])];
  await releaseOrContinueStation(sizeBinsUsed, log, station?.label || run.stationId);
}

/**
 * Shared tail of "an analysis just finished" — used by finishAnalysis()
 * above for every timer-driven instrument, and by roulette-engine.js once
 * an LCMS spectra request's upload (or a failed, 0-spectra spin) completes.
 * Releases the whole station back to "idle" once every size bin has been
 * used, otherwise returns to "awaiting_analysis" so another bin/instrument
 * combo can run against the same filtered sample.
 */
export async function releaseOrContinueStation(sizeBinsUsed, log, stationLabel) {
  const adv = await getAdvanced();
  if (!adv) return;
  const allBinsUsed = sizeBinsUsed.length >= TETHER_CONFIG.SIZE_BINS.length;

  if (allBinsUsed) {
    log = appendLog(log, `All size bins analyzed — ${stationLabel} automatically released.`);
    await saveAdvanced({
      lockedStationId: null,
      phase: "idle",
      requestedVolumeL: null,
      currentFiltrationNumber: null,
      facsBinTotals: null,
      facsCellTotals: null,
      facsVesicleTotals: null,
      incubationVolumeUsedL: 0,
      sizeBinsUsed: [],
      selectedSizeBins: [],
      selectedInstrument: null,
      selectedWorkup: null,
      currentRun: null,
      statusLog: log
    });
  } else {
    await saveAdvanced({
      phase: "awaiting_analysis",
      sizeBinsUsed,
      selectedSizeBins: [],
      selectedInstrument: null,
      selectedWorkup: null,
      currentRun: null,
      statusLog: log
    });
  }
}

// ===================== Incubations carousel =====================
// 5 trays x 12 vials per station (TETHER_CONFIG.INCUBATION_*), 30 mL/vial —
// drawn from the Dissolved Water Fraction budget (the current sample's
// requestedVolumeL, minus incubationVolumeUsedL already spent) rather than
// a specific particle size bin. One reagent per tray (shared by all 12
// vials — see validSameReagent/reagentAlreadyUsed), and a reagent can only
// be used once per station. A Sample vial also needs the tray's own
// selected size bins to cover the bottom 3 particle buckets (incubations.py
// enforces this; see TETHER_CONFIG.INCUBATION_SAMPLE_REQUIRED_BINS) or it
// auto-fails regardless of what IncubationsAdmin records. No duration
// limit. Submitting a tray does NOT hold the group lock — it releases
// immediately (releaseOrContinueStation, same as finishing any other
// instrument) while the tray itself keeps running independently in the
// background (its own timer, see scheduleTrayTick); see
// Phase1_DeployTether.html's "Incubation Status" tab for the live list of
// in-flight/complete trays. Otherwise this mirrors base-station-engine.js's
// carousel — see that file's own docstring for the two-trigger (timer +
// admin) resolution design and why claimIncubationTrayForGeneration() must
// be a transaction.

function validIncubationVial(v) {
  return !!(
    v && v.reagent && v.controlType &&
    v.temperatureC != null && v.temperatureC >= TETHER_CONFIG.INCUBATION_MIN_TEMPERATURE_C
    && v.temperatureC <= TETHER_CONFIG.INCUBATION_MAX_TEMPERATURE_C &&
    v.durationMinutes > 0
  );
}

// A tray is one single reagent — every vial in it must match the first.
function allSameReagent(vials) {
  return vials.every((v) => v.reagent === vials[0].reagent);
}

// A reagent can only be used by one tray per station — true once any OTHER
// (non-"unused") tray in this station's carousel was submitted with it.
function reagentAlreadyUsedElsewhere(trays, trayIndex, reagent) {
  return trays.some((t, i) => i !== trayIndex && t.status !== "unused" && t.vials?.[0]?.reagent === reagent);
}

/** Submits a fully-configured tray in one shot — vials is the full
 * INCUBATION_VIALS_PER_TRAY-length array of { reagent, controlType,
 * temperatureC, durationMinutes }, collected client-side (not persisted
 * incrementally; see Phase1_DeployTether.html's draftVials — writing each
 * vial to Firestore as it was filled in used to mean the live listener's
 * own re-render could rebuild the form mid-edit and wipe out whatever
 * hadn't been committed yet in OTHER fields). Draws
 * VIALS_PER_TRAY*VIAL_VOLUME_ML mL from the Dissolved Water Fraction budget
 * immediately, then releases the group lock right away (as if the
 * instrument run had already finished) — the tray itself keeps running
 * independently in the background (see scheduleTrayTick). */
export async function submitIncubationTray(trayIndex, vials) {
  const adv = await getAdvanced();
  if (!adv || adv.phase !== "awaiting_analysis") {
    throw new Error("No filtered sample is ready for incubations.");
  }
  if (adv.selectedInstrument !== "Incubations") throw new Error("Select Incubations as the instrument.");
  const selectedBins = adv.selectedSizeBins || [];
  if (selectedBins.length === 0) throw new Error("Select at least one size bin.");
  const usedSet = new Set(adv.sizeBinsUsed || []);
  if (selectedBins.some((b) => usedSet.has(b))) {
    throw new Error("One of the selected bins has already been analyzed for this sample.");
  }
  await ensureStationIncubationCarousel(adv.lockedStationId);

  const t = await getTetherSnapshot();
  const station = findStation(t, adv.lockedStationId);
  if (!station) throw new Error("Station not found.");

  const tray = station.incubationCarousel.trays[trayIndex];
  if (!tray || tray.status !== "unused") throw new Error("This tray is not available.");
  if (!Array.isArray(vials) || vials.length !== TETHER_CONFIG.INCUBATION_VIALS_PER_TRAY || !vials.every(validIncubationVial)) {
    throw new Error(
      `Configure all ${TETHER_CONFIG.INCUBATION_VIALS_PER_TRAY} vials (reagent, control type, 0-100°C, >0 min) before submitting.`
    );
  }
  if (!allSameReagent(vials)) {
    throw new Error("Every vial in a tray must use the same reagent.");
  }
  if (reagentAlreadyUsedElsewhere(station.incubationCarousel.trays, trayIndex, vials[0].reagent)) {
    throw new Error(`${vials[0].reagent} has already been used by another tray at this station.`);
  }

  const requiredL = (TETHER_CONFIG.INCUBATION_VIALS_PER_TRAY * TETHER_CONFIG.INCUBATION_VIAL_VOLUME_ML) / 1000;
  const usedL = adv.incubationVolumeUsedL || 0;
  const availableL = (adv.requestedVolumeL || 0) - usedL;
  if (availableL + 1e-9 < requiredL) {
    throw new Error(
      `Only ${availableL.toFixed(3)} L remain in the Dissolved Water Fraction — incubations need ${requiredL} L.`
    );
  }

  const now = Date.now();
  const longestMinutes = Math.max(...vials.map((v) => v.durationMinutes));
  const lockSeconds = longestMinutes * TETHER_CONFIG.INCUBATION_LOCK_SECONDS_PER_GAME_MINUTE;
  const endsAt = now + lockSeconds * 1000;
  const particleBins = selectedBins.map((b) => SIZE_BIN_PARTICLE_KEY[b]).filter(Boolean);
  const stationId = adv.lockedStationId;

  await updateStationIncubationTray(stationId, trayIndex, {
    status: "locked",
    vials: vials.map((v) => ({ ...v, outcome: null })),
    selectedParticleBins: particleBins,
    stationLabel: station.label,
    filtrationNumber: adv.currentFiltrationNumber,
    depthM: station.assignedDepthM,
    xM: t?.tetherX,
    yM: t?.tetherY,
    submittedAt: now,
    lockEndsAt: endsAt,
    timerElapsed: false,
    adminResolvedAt: null,
    filesGenerated: false,
    results: null
  });

  const sizeBinsUsed = [...new Set([...(adv.sizeBinsUsed || []), ...selectedBins])];
  const log = appendLog(
    adv.statusLog,
    `Incubation Tray ${trayIndex + 1} started at ${station.label} — ` +
    `${TETHER_CONFIG.INCUBATION_VIALS_PER_TRAY} vials, ${requiredL} L from Dissolved Water Fraction. ` +
    `See Incubation Status for progress.`
  );
  await saveAdvanced({ incubationVolumeUsedL: usedL + requiredL });
  await releaseOrContinueStation(sizeBinsUsed, log, station.label);
  scheduleTrayTick(stationId, trayIndex, endsAt);
}

async function markTrayTimerElapsed(stationId, trayIndex) {
  const tray = await updateStationIncubationTray(stationId, trayIndex, { timerElapsed: true });
  if (tray?.adminResolvedAt) {
    await resolveTray(stationId, trayIndex);
    return;
  }
  const adv = await getAdvanced();
  if (adv) {
    await saveAdvanced({
      statusLog: appendLog(
        adv.statusLog,
        `Incubation Tray ${trayIndex + 1} incubation time complete — awaiting IncubationsAdmin to record results.`
      )
    });
  }
}

/** Called by incubations-admin.html once every vial in this tray has a
 * recorded success/failure. outcomes: array of INCUBATION_VIALS_PER_TRAY
 * "success"|"failed". */
export async function recordIncubationTrayOutcomes(stationId, trayIndex, outcomes) {
  const t = await getTetherSnapshot();
  const station = findStation(t, stationId);
  const tray = station?.incubationCarousel?.trays?.[trayIndex];
  if (!tray || tray.status !== "locked") throw new Error("This tray is not awaiting results.");
  if (!Array.isArray(outcomes) || outcomes.length !== tray.vials.length) {
    throw new Error("Must record an outcome for every vial.");
  }

  const vials = tray.vials.map((v, i) => ({ ...v, outcome: outcomes[i] }));
  const updated = await updateStationIncubationTray(stationId, trayIndex, { vials, adminResolvedAt: Date.now() });
  if (updated.timerElapsed) {
    await resolveTray(stationId, trayIndex);
  }
}

/** Generates+uploads this tray's vial files (one upload per non-suppressed
 * vial — an IncubationsAdmin-recorded "failed" produces no file at all, see
 * incubations.py). Callable from either trigger (the lock timer, via
 * markTrayTimerElapsed, or IncubationsAdmin, via
 * recordIncubationTrayOutcomes) — safe to call from both;
 * claimIncubationTrayForGeneration ensures only the first caller proceeds.
 * Doesn't touch the group lock at all — submitIncubationTray already
 * released it immediately on submission. */
export async function resolveTray(stationId, trayIndex) {
  const tray = await claimIncubationTrayForGeneration(stationId, trayIndex);
  if (!tray) return;

  let results = [];
  let anyFailed = false;
  try {
    const response = await fetch(TETHER_CONFIG.GENERATE_INCUBATION_TRAY_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        group: GROUP,
        stationId,
        stationLabel: tray.stationLabel,
        filtrationNumber: tray.filtrationNumber,
        trayIndex,
        depthM: tray.depthM,
        xM: tray.xM,
        yM: tray.yM,
        vials: tray.vials,
        selectedParticleBins: tray.selectedParticleBins
      })
    });
    const rawResponse = await response.text();
    if (!response.ok) throw new Error(`Cloud Function HTTP ${response.status}: ${rawResponse.slice(0, 200)}`);
    const result = JSON.parse(rawResponse);
    results = result.vials || [];
    anyFailed = results.some((r) => r.failed);
  } catch (err) {
    console.error(`Incubation tray generation failed for WhiteWhale ${stationId} tray ${trayIndex}`, err);
    anyFailed = true;
  }

  try {
    await updateStationIncubationTray(stationId, trayIndex, { status: "complete", filesGenerated: true, results });
    const adv = await getAdvanced();
    const label = `Incubation Tray ${trayIndex + 1}`;
    await saveAdvanced({
      statusLog: appendLog(
        adv?.statusLog,
        anyFailed
          ? `${label} complete with some upload failures — see Drive.`
          : `${label} complete — files available in Drive.`
      )
    });
  } catch (err) {
    console.error(`Failed to finalize WhiteWhale incubation tray ${stationId}/${trayIndex} after generation`, err);
  }
}

/** Defensive catch-up for incubations-admin.html: if a tray is still
 * "locked" but both conditions are already true (e.g. no WhiteWhale tab
 * reopened to notice), resolve it now instead of waiting. */
export async function catchUpIncubationTray(stationId, trayIndex) {
  const t = await getTetherSnapshot();
  const tray = findStation(t, stationId)?.incubationCarousel?.trays?.[trayIndex];
  if (tray?.status === "locked" && tray.timerElapsed && tray.adminResolvedAt) {
    await resolveTray(stationId, trayIndex);
  }
}

// ===================== Load-time catch-up + live updates =====================

/** Catches up every pending incubation tray across every station — each
 * runs on its own independent timer (see scheduleTrayTick) now that
 * submitting a tray no longer holds the group lock, so there can be several
 * in flight across several stations at once, unrelated to adv.currentRun. */
async function catchUpIncubationTimers() {
  const t = await getTetherSnapshot();
  (t?.stations || []).forEach((station) => {
    (station.incubationCarousel?.trays || []).forEach((tray, trayIndex) => {
      if (tray.status !== "locked" || tray.timerElapsed) return;
      if (Date.now() >= tray.lockEndsAt) {
        markTrayTimerElapsed(station.id, trayIndex).catch(console.error);
      } else {
        scheduleTrayTick(station.id, trayIndex, tray.lockEndsAt);
      }
    });
  });
}

export async function catchUpAdvancedStation() {
  await catchUpIncubationTimers();

  const adv = await getAdvanced();
  if (!adv || !adv.currentRun) return;

  if (Date.now() >= adv.currentRun.endsAt) {
    await tick();
    await catchUpAdvancedStation();
  } else {
    scheduleTick(adv.currentRun.endsAt);
  }
}

/** Subscribes to live updates for the advanced-station doc. Returns the unsubscribe fn. */
export function listenToAdvancedStation(callback) {
  return onSnapshot(advancedRef(), (snap) => {
    callback(snap.exists() ? snap.data() : null);
  });
}
