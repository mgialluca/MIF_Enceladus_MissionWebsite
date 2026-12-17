// Base-station engine for HIVE's "advanced data collection" feature.
// One shared doc for the whole HIVE group — a single physical base station
// that can select/prep/analyze exactly one drone's sample at a time. Every
// sample is analyzed bulk — there is no pre-filtration step. Setup fields
// (selection/instrument/volume/reagent) persist immediately on change;
// "Analyze Sample" locks them into a currentRun and drives a
// client-side setTimeout, same pattern as drone-engine.js and the WhiteWhale
// tether engine, including catch-up on load.
//
// Firestore doc: groups/HIVE/baseStation/state (see docs/firestore-schema-dronegame.md)

import { db } from "../../firebase-init.js";
import {
  doc, getDoc, setDoc, onSnapshot, runTransaction
} from "https://www.gstatic.com/firebasejs/10.13.0/firebase-firestore.js";

import { MISSION_CONFIG, scaledBaseStationSeconds } from "./config.js";

const { MIN_ANALYSIS_VOLUME_L, FC_MAX_VOLUME_L } = MISSION_CONFIG;
import { getDroneSnapshot, applyDroneSampleUpdate, returnDroneToOcean } from "./drone-engine.js";

const GROUP = "HIVE";
const DEPLETED_EPSILON = 0.001;
const { INCUBATION_VIALS_PER_TRAY: VIALS_PER_TRAY, INCUBATION_VIAL_VOLUME_ML: VIAL_VOLUME_ML } = MISSION_CONFIG;

function baseStationRef() {
  return doc(db, "groups", GROUP, "baseStation", "state");
}

export async function getBaseStation() {
  const snap = await getDoc(baseStationRef());
  return snap.exists() ? snap.data() : null;
}

async function saveBaseStation(patch) {
  await setDoc(baseStationRef(), { ...patch, lastUpdated: Date.now() }, { merge: true });
}

/** One tray slot — matches _initial_incubation_tray() in functions/main.py. */
function initialIncubationTray() {
  return {
    status: "unused",
    vials: Array(VIALS_PER_TRAY).fill(null),
    fundingDroneId: null,
    submittedAt: null,
    lockEndsAt: null,
    timerElapsed: false,
    adminResolvedAt: null,
    filesGenerated: false,
    results: null
  };
}

function initialIncubationCarousel() {
  return { trays: Array.from({ length: MISSION_CONFIG.INCUBATION_TRAYS_PER_CAROUSEL }, initialIncubationTray) };
}

function initialBaseStationState() {
  return {
    selectedDroneId: null,
    volumeToAnalyzeL: null,
    instrument: null,
    stationStatus: "standby",
    currentRun: null,
    statusLog: [],
    incubationCarousel: initialIncubationCarousel()
  };
}

/**
 * Backfills incubationCarousel for a base-station doc that existed before
 * the Incubations feature shipped (reset_group/selectDrone's fresh-doc path
 * already includes it; a doc created before that change never got the new
 * field just because the initializer changed). Called before anything
 * reads or writes incubationCarousel, so a pre-existing session's doc
 * self-heals the first time someone opens the carousel instead of silently
 * rendering empty / throwing on a `.trays` read of undefined.
 */
export async function ensureIncubationCarousel() {
  const bs = await getBaseStation();
  if (bs && !bs.incubationCarousel) {
    await saveBaseStation({ incubationCarousel: initialIncubationCarousel() });
  }
}

// Newest-first, capped to the most recent 20 — matches the scrollable log's display order.
function appendLog(existingLog, message) {
  return [{ message, at: Date.now() }, ...(existingLog || [])].slice(0, 20);
}

// The base station is only ever busy with a normal single-instrument
// analysis — submitting an Incubations tray does NOT occupy the station at
// all (see submitIncubationTray's docstring); it runs in the background,
// tracked independently per-tray, while the station goes right back to
// standby for other work.
function isStationBusy(bs) {
  return bs?.stationStatus === "analyzing";
}

// ===================== Timer scheduling =====================

let scheduledTimer = null;

function scheduleTick(atTimestampMs) {
  if (scheduledTimer) { clearTimeout(scheduledTimer); scheduledTimer = null; }
  if (atTimestampMs == null) return;
  const delay = Math.max(0, atTimestampMs - Date.now());
  scheduledTimer = setTimeout(() => { tick().catch(console.error); }, delay);
}

// Incubation trays run independently of the single station-busy timer above
// — several trays can be incubating at once while the station itself is
// free for other work, so each tray gets its own setTimeout rather than
// sharing scheduledTimer/currentRun.
const trayTimers = new Map();

function scheduleTrayTick(trayIndex, atTimestampMs) {
  const existing = trayTimers.get(trayIndex);
  if (existing) { clearTimeout(existing); trayTimers.delete(trayIndex); }
  if (atTimestampMs == null) return;
  const delay = Math.max(0, atTimestampMs - Date.now());
  trayTimers.set(trayIndex, setTimeout(() => {
    trayTimers.delete(trayIndex);
    markTrayTimerElapsed(trayIndex).catch(console.error);
  }, delay));
}

// ===================== Setup actions (persist immediately, no timers) =====================
// All four are no-ops while an analysis is in progress — the whole setup is
// locked until the current run completes.

export async function selectDrone(droneId) {
  const bs = await getBaseStation();
  if (isStationBusy(bs)) {
    throw new Error("Cannot change the selected drone while a run is in progress.");
  }
  if (!bs) {
    await saveBaseStation({ ...initialBaseStationState(), selectedDroneId: droneId });
    return;
  }
  await saveBaseStation({ selectedDroneId: droneId });
}

export async function setVolumeToAnalyze(volumeL) {
  const bs = await getBaseStation();
  if (isStationBusy(bs)) return;
  await saveBaseStation({ volumeToAnalyzeL: volumeL });
}

export async function setInstrument(instrument) {
  const bs = await getBaseStation();
  if (isStationBusy(bs)) return;
  await saveBaseStation({ instrument: instrument || null });
}

// ===================== Return to Ocean (callable from the base-station tab) =====================

/**
 * Returns any docked drone to the ocean, from the base-station tab. Blocked
 * only for the drone currently being analyzed/funding an incubation tray;
 * every other docked drone (including the selected-but-not-yet-analyzing
 * one) can be returned anytime.
 */
export async function returnToOcean(droneId) {
  const bs = await getBaseStation();
  if (isStationBusy(bs) && (bs.currentRun?.droneId === droneId || bs.currentRun?.fundingDroneId === droneId)) {
    throw new Error(`${droneId} is currently being used and cannot be returned yet.`);
  }
  await returnDroneToOcean(GROUP, droneId);
  if (bs?.selectedDroneId === droneId) {
    await saveBaseStation({ selectedDroneId: null });
  }
}

// ===================== Analyze Sample =====================

export async function analyzeSample() {
  const bs = await getBaseStation();
  if (!bs) throw new Error("Base station state not found — ask an admin to reset HIVE.");
  if (isStationBusy(bs)) throw new Error("A run is already in progress.");
  if (!bs.selectedDroneId) throw new Error("Select a drone first.");
  if (!bs.instrument) throw new Error("Choose an instrument.");
  if (bs.instrument === "Incubation") {
    throw new Error("Open the Incubations carousel and submit a tray instead of Analyze Sample.");
  }

  const volumeL = Number(bs.volumeToAnalyzeL);
  if (!(volumeL >= MIN_ANALYSIS_VOLUME_L)) {
    throw new Error(`Enter a sample volume of at least ${MIN_ANALYSIS_VOLUME_L * 1000} mL.`);
  }
  if (bs.instrument === "FC" && volumeL > FC_MAX_VOLUME_L + DEPLETED_EPSILON) {
    throw new Error(`Flow Cytometry (FC) is restricted to ${FC_MAX_VOLUME_L * 1000} mL samples.`);
  }

  const drone = await getDroneSnapshot(GROUP, bs.selectedDroneId);
  if (!drone || drone.status !== "docked_to_base" || !drone.sample) {
    throw new Error(`${bs.selectedDroneId} is not currently docked with a sample.`);
  }
  if (volumeL > drone.sample.volumeL + DEPLETED_EPSILON) {
    throw new Error(`Only ${drone.sample.volumeL} L remain in ${bs.selectedDroneId}'s sample.`);
  }

  const now = Date.now();
  const durationSeconds = scaledBaseStationSeconds(MISSION_CONFIG.BASE_STATION_INSTRUMENT_SECONDS);

  const currentRun = {
    type: "analysis",
    droneId: bs.selectedDroneId,
    volumeToAnalyzeL: volumeL,
    instrument: bs.instrument,
    originPosition: drone.sample.originPosition,
    startedAt: now,
    endsAt: now + durationSeconds * 1000
  };

  const message = `Analyzing Sample: ${bs.instrument} on ${bs.selectedDroneId} — ${volumeL} L`;

  await saveBaseStation({
    stationStatus: "analyzing",
    currentRun,
    statusLog: appendLog(bs.statusLog, message)
  });
  scheduleTick(currentRun.endsAt);
}

// ===================== Tick: completes the run in progress =====================

async function tick() {
  const bs = await getBaseStation();
  if (!bs || !isStationBusy(bs) || !bs.currentRun) return;

  const now = Date.now();
  if (now < bs.currentRun.endsAt) {
    scheduleTick(bs.currentRun.endsAt);
    return;
  }

  await finishAnalysis(bs);
}

async function finishAnalysis(bs) {
  const run = bs.currentRun;
  let log = bs.statusLog || [];

  try {
    const url = MISSION_CONFIG.INSTRUMENT_FUNCTION_URLS[run.instrument];
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        group: GROUP,
        droneId: run.droneId,
        volumeL: run.volumeToAnalyzeL,
        originPosition: run.originPosition
      })
    });
    const rawResponse = await response.text();
    if (!response.ok) throw new Error(`Cloud Function HTTP ${response.status}: ${rawResponse.slice(0, 200)}`);
    const result = JSON.parse(rawResponse);

    log = appendLog(log, `Analyzation complete, results in ${result.filename}`);

    const remaining = await applyDroneSampleUpdate(GROUP, run.droneId, run.volumeToAnalyzeL);
    if (remaining != null && remaining <= DEPLETED_EPSILON) {
      await returnDroneToOcean(GROUP, run.droneId);
      log = appendLog(log, `${run.droneId}: Sample Depleted, Returning to Ocean`);
    }
  } catch (err) {
    console.error(`Base station analysis failed for ${run.droneId}`, err);
    log = appendLog(log, `Analysis failed for ${run.droneId}: ${err.message}`);
  }

  const patch = {
    stationStatus: "standby",
    currentRun: null,
    statusLog: log
  };

  // If the analyzed drone is no longer docked (e.g. depleted -> auto-returned),
  // drop the selection so the UI naturally greys back out.
  const stillDocked = await getDroneSnapshot(GROUP, run.droneId);
  if (bs.selectedDroneId === run.droneId && (!stillDocked || stillDocked.status !== "docked_to_base")) {
    patch.selectedDroneId = null;
  }

  await saveBaseStation(patch);
}

// ===================== Incubations carousel =====================
// 5 trays x 12 vials (MISSION_CONFIG.INCUBATION_*), 30 mL/vial drawn from
// one docked drone's bladder, one reagent per tray (shared by all 12 of its
// vials — see validSameReagent/reagentAlreadyUsed), no duration limit.
// Submitting a tray does NOT lock the base station — it starts running in
// the background (its own independent timer, see scheduleTrayTick) while
// the station immediately goes back to standby for other work; see
// Phase1_ReleaseDrones.html's "Incubation Status" tab for the live list of
// in-flight/complete trays. A tray stays "locked" until BOTH its own lock
// timer elapses (markTrayTimerElapsed) AND IncubationsAdmin records every
// vial's outcome (recordIncubationTrayOutcomes, called from
// incubations-admin.html). Whichever happens second calls resolveTray(),
// which atomically claims the tray (claimTrayForGeneration) before
// generating/uploading anything — without that claim, the timer-side and
// admin-side paths could both pass their own checks and independently
// generate the same tray twice (the exact double-generation bug found and
// fixed in WhiteWhale's roulette-engine.js; fixed here from the start).

async function updateTray(trayIndex, fields) {
  const bs = await getBaseStation();
  if (!bs) return null;
  const trays = bs.incubationCarousel.trays.map((t, i) => (i === trayIndex ? { ...t, ...fields } : t));
  await saveBaseStation({ incubationCarousel: { trays } });
  return trays[trayIndex];
}

function validIncubationVial(v) {
  return !!(
    v && v.reagent && v.controlType &&
    v.temperatureC != null && v.temperatureC >= MISSION_CONFIG.INCUBATION_MIN_TEMPERATURE_C
    && v.temperatureC <= MISSION_CONFIG.INCUBATION_MAX_TEMPERATURE_C &&
    v.durationMinutes > 0
  );
}

// A tray is one single reagent — every vial in it must match the first.
function allSameReagent(vials) {
  return vials.every((v) => v.reagent === vials[0].reagent);
}

// A reagent can only be used by one tray per carousel — true once any
// OTHER (non-"unused") tray in this carousel was submitted with it.
function reagentAlreadyUsedElsewhere(trays, trayIndex, reagent) {
  return trays.some((t, i) => i !== trayIndex && t.status !== "unused" && t.vials?.[0]?.reagent === reagent);
}

/** Submits a fully-configured tray in one shot — vials is the full
 * VIALS_PER_TRAY-length array of { reagent, controlType, temperatureC,
 * durationMinutes }, collected client-side (not persisted incrementally;
 * see Phase1_ReleaseDrones.html's draftVials — writing each vial to
 * Firestore as it was filled in used to mean the live listener's own
 * re-render could rebuild the form mid-edit and wipe out whatever hadn't
 * been committed yet in OTHER fields). Draws VIALS_PER_TRAY*VIAL_VOLUME_ML
 * mL from the currently selected drone immediately, then runs independently
 * in the background (see scheduleTrayTick) — this does NOT occupy the base
 * station at all; it's free for other work right away. */
export async function submitIncubationTray(trayIndex, vials) {
  await ensureIncubationCarousel();
  const bs = await getBaseStation();
  if (!bs) throw new Error("Base station state not found.");
  if (isStationBusy(bs)) throw new Error("A run is already in progress.");
  if (!bs.selectedDroneId) throw new Error("Select a drone first.");

  const tray = bs.incubationCarousel.trays[trayIndex];
  if (!tray || tray.status !== "unused") throw new Error("This tray is not available.");
  if (!Array.isArray(vials) || vials.length !== VIALS_PER_TRAY || !vials.every(validIncubationVial)) {
    throw new Error(`Configure all ${VIALS_PER_TRAY} vials (reagent, control type, 0-100°C, >0 min) before submitting.`);
  }
  if (!allSameReagent(vials)) {
    throw new Error("Every vial in a tray must use the same reagent.");
  }
  if (reagentAlreadyUsedElsewhere(bs.incubationCarousel.trays, trayIndex, vials[0].reagent)) {
    throw new Error(`${vials[0].reagent} has already been used by another tray in this carousel.`);
  }

  const requiredL = (VIALS_PER_TRAY * VIAL_VOLUME_ML) / 1000;
  const drone = await getDroneSnapshot(GROUP, bs.selectedDroneId);
  if (!drone || drone.status !== "docked_to_base" || !drone.sample) {
    throw new Error(`${bs.selectedDroneId} is not currently docked with a sample.`);
  }
  if (drone.sample.volumeL + DEPLETED_EPSILON < requiredL) {
    throw new Error(`Only ${drone.sample.volumeL} L remain in ${bs.selectedDroneId}'s sample — incubations need ${requiredL} L.`);
  }

  const now = Date.now();
  const longestMinutes = Math.max(...vials.map((v) => v.durationMinutes));
  const lockSeconds = scaledBaseStationSeconds(
    longestMinutes * MISSION_CONFIG.INCUBATION_LOCK_SECONDS_PER_GAME_MINUTE
  );
  const endsAt = now + lockSeconds * 1000;
  const fundingDroneId = bs.selectedDroneId;

  await updateTray(trayIndex, {
    status: "locked",
    vials: vials.map((v) => ({ ...v, outcome: null })),
    fundingDroneId,
    originPosition: drone.sample.originPosition,
    submittedAt: now,
    lockEndsAt: endsAt,
    timerElapsed: false,
    adminResolvedAt: null,
    filesGenerated: false,
    results: null
  });

  const remaining = await applyDroneSampleUpdate(GROUP, fundingDroneId, requiredL);

  const patch = {
    statusLog: appendLog(
      bs.statusLog,
      `Incubation Tray ${trayIndex + 1} started on ${fundingDroneId} — ${VIALS_PER_TRAY} vials, ${requiredL} L. See Incubation Status for progress.`
    )
  };
  if (remaining != null && remaining <= DEPLETED_EPSILON) {
    await returnDroneToOcean(GROUP, fundingDroneId);
    patch.selectedDroneId = null;
  }
  await saveBaseStation(patch);
  scheduleTrayTick(trayIndex, endsAt);
}

async function markTrayTimerElapsed(trayIndex) {
  const tray = await updateTray(trayIndex, { timerElapsed: true });
  const bs = await getBaseStation();
  if (tray?.adminResolvedAt) {
    await resolveTray(trayIndex);
  } else {
    await saveBaseStation({
      statusLog: appendLog(
        bs.statusLog,
        `Incubation Tray ${trayIndex + 1} incubation time complete — awaiting IncubationsAdmin to record results.`
      )
    });
  }
}

/** Called by incubations-admin.html once every vial in this tray has a
 * recorded success/failure. outcomes: array of VIALS_PER_TRAY "success"|"failed". */
export async function recordIncubationTrayOutcomes(trayIndex, outcomes) {
  const bs = await getBaseStation();
  const tray = bs?.incubationCarousel?.trays?.[trayIndex];
  if (!tray || tray.status !== "locked") throw new Error("This tray is not awaiting results.");
  if (!Array.isArray(outcomes) || outcomes.length !== tray.vials.length) {
    throw new Error("Must record an outcome for every vial.");
  }

  const vials = tray.vials.map((v, i) => ({ ...v, outcome: outcomes[i] }));
  const updated = await updateTray(trayIndex, { vials, adminResolvedAt: Date.now() });

  if (updated.timerElapsed) {
    await resolveTray(trayIndex);
  }
}

/** Atomically claims a "locked" tray for generation (only once both
 * timerElapsed and adminResolvedAt are true) — see the module docstring
 * above for why this needs to be a transaction, not a plain read+check. */
async function claimTrayForGeneration(trayIndex) {
  try {
    return await runTransaction(db, async (tx) => {
      const snap = await tx.get(baseStationRef());
      if (!snap.exists()) return null;
      const bs = snap.data();
      const tray = bs.incubationCarousel?.trays?.[trayIndex];
      if (!tray || tray.status !== "locked" || !tray.timerElapsed || !tray.adminResolvedAt) return null;
      const trays = bs.incubationCarousel.trays.map((t, i) => (i === trayIndex ? { ...t, status: "generating" } : t));
      tx.update(baseStationRef(), { "incubationCarousel.trays": trays });
      return tray;
    });
  } catch (err) {
    console.error("Failed to claim HIVE incubation tray", err);
    return null;
  }
}

/** Generates+uploads this tray's vial files (one upload per non-suppressed
 * vial — an IncubationsAdmin-recorded "failed" produces no file at all, see
 * incubations.py). Callable from either trigger (the lock timer, via
 * markTrayTimerElapsed, or IncubationsAdmin, via
 * recordIncubationTrayOutcomes) — safe to call from both;
 * claimTrayForGeneration ensures only the first caller proceeds. Doesn't
 * touch stationStatus/currentRun at all — submitting a tray never occupied
 * the station in the first place (see submitIncubationTray). */
export async function resolveTray(trayIndex) {
  const tray = await claimTrayForGeneration(trayIndex);
  if (!tray) return;

  let results = [];
  let anyFailed = false;
  try {
    const response = await fetch(MISSION_CONFIG.GENERATE_INCUBATION_TRAY_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        group: GROUP,
        droneId: tray.fundingDroneId,
        originPosition: tray.originPosition,
        trayIndex,
        vials: tray.vials
      })
    });
    const rawResponse = await response.text();
    if (!response.ok) throw new Error(`Cloud Function HTTP ${response.status}: ${rawResponse.slice(0, 200)}`);
    const result = JSON.parse(rawResponse);
    results = result.vials || [];
    anyFailed = results.some((r) => r.failed);
  } catch (err) {
    console.error(`Incubation tray generation failed for HIVE tray ${trayIndex}`, err);
    anyFailed = true;
  }

  try {
    await updateTray(trayIndex, { status: "complete", filesGenerated: true, results });
    const freshBs = await getBaseStation();
    const label = `Incubation Tray ${trayIndex + 1}`;
    await saveBaseStation({
      statusLog: appendLog(
        freshBs?.statusLog,
        anyFailed
          ? `${label} complete with some upload failures — see Drive.`
          : `${label} complete — files available in Drive.`
      )
    });
  } catch (err) {
    console.error(`Failed to finalize HIVE incubation tray ${trayIndex} after generation`, err);
  }
}

/** Defensive catch-up for incubations-admin.html: if a tray is still
 * "locked" but both conditions are already true (e.g. the base station's
 * own tab never reopened to notice), resolve it now instead of waiting. */
export async function catchUpIncubationTray(trayIndex) {
  const bs = await getBaseStation();
  const tray = bs?.incubationCarousel?.trays?.[trayIndex];
  if (tray?.status === "locked" && tray.timerElapsed && tray.adminResolvedAt) {
    await resolveTray(trayIndex);
  }
}

// ===================== Load-time catch-up + live updates =====================

export async function catchUpBaseStation() {
  const bs = await getBaseStation();
  if (!bs) return;

  // Incubation trays run on their own independent timers (see
  // scheduleTrayTick) — catch each pending one up separately from the
  // station-busy flow below, since the station itself may be idle while
  // several trays are still incubating in the background.
  (bs.incubationCarousel?.trays || []).forEach((tray, trayIndex) => {
    if (tray.status !== "locked" || tray.timerElapsed) return;
    if (Date.now() >= tray.lockEndsAt) {
      markTrayTimerElapsed(trayIndex).catch(console.error);
    } else {
      scheduleTrayTick(trayIndex, tray.lockEndsAt);
    }
  });

  if (!isStationBusy(bs) || !bs.currentRun) return;

  if (Date.now() >= bs.currentRun.endsAt) {
    await tick();
    await catchUpBaseStation();
  } else {
    scheduleTick(bs.currentRun.endsAt);
  }
}

/** Subscribes to live updates for the base station doc. Returns the unsubscribe function. */
export function listenToBaseStation(callback) {
  return onSnapshot(baseStationRef(), (snap) => {
    callback(snap.exists() ? snap.data() : null);
  });
}
