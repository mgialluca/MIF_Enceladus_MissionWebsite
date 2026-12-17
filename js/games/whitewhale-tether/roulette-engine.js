// RouletteWench engine — the other half of the LCMS Spectra pipeline started
// by advanced-station-engine.js's startAnalysis() (see startLcmsSpectraRequest
// there). At most one request is ever pending at a time (the group-wide
// advanced-data lock stays held the whole time — see that file's docstring),
// so a single doc is enough; no real multi-item Firestore queue is needed.
//
// Firestore doc: groups/WhiteWhale/lcmsSpectraRequest/state
//
// Flow once RouletteWench records a spin: submitRouletteResult() computes
// how many spectra it earned and schedules a client-side setTimeout for
// TETHER_CONFIG.ROULETTE_SPECTRA_UPLOAD_DELAY_SECONDS later (0 for now; same
// setTimeout + catch-up-on-load pattern as every other timer in this
// project). When that fires, resolveRequest() calls the generation Cloud
// Function (skipped entirely for a failed, 0-spectra spin), deletes the
// request doc, and hands the station back to advanced-station-engine.js's
// releaseOrContinueStation() — exactly like any other instrument's analysis
// finishing.

import { db } from "../../firebase-init.js";
import {
  doc, getDoc, setDoc, deleteDoc, onSnapshot, runTransaction
} from "https://www.gstatic.com/firebasejs/10.13.0/firebase-firestore.js";

import { TETHER_CONFIG } from "./config.js";
import { getAdvanced, releaseOrContinueStation } from "./advanced-station-engine.js";

const GROUP = "WhiteWhale";

function requestRef() {
  return doc(db, "groups", GROUP, "lcmsSpectraRequest", "state");
}

export async function getPendingRouletteRequest() {
  const snap = await getDoc(requestRef());
  return snap.exists() ? snap.data() : null;
}

/** Subscribes to live updates for the pending-request doc. Returns the unsubscribe fn. */
export function listenToRouletteRequest(callback) {
  return onSnapshot(requestRef(), (snap) => {
    callback(snap.exists() ? snap.data() : null);
  });
}

/**
 * Roulette rules: red, or any number <= 1 regardless of color, means the
 * instrument failed outright (0 spectra). Black and a number > 1 earns the
 * floor of half that number (black 7 -> 3).
 */
export function spectraEarned(color, number) {
  const n = Number(number);
  if (color !== "black" || n <= 1) return 0;
  return Math.floor(n / 2);
}

let scheduledTimer = null;

function scheduleResolve(atTimestampMs) {
  if (scheduledTimer) { clearTimeout(scheduledTimer); scheduledTimer = null; }
  if (atTimestampMs == null) return;
  const delay = Math.max(0, atTimestampMs - Date.now());
  scheduledTimer = setTimeout(() => { resolveRequest().catch(console.error); }, delay);
}

/** Called by RouletteWench's page once the admin enters a spin's color/number. */
export async function submitRouletteResult(color, number) {
  const request = await getPendingRouletteRequest();
  if (!request || request.status !== "pending") {
    throw new Error("No LCMS spectra request is awaiting a roulette result.");
  }
  if (color !== "red" && color !== "black") throw new Error("Select red or black.");
  if (number === "" || number == null || Number.isNaN(Number(number))) {
    throw new Error("Enter the number the ball landed on.");
  }

  const nSpectra = spectraEarned(color, number);
  const now = Date.now();
  const delayMs = TETHER_CONFIG.ROULETTE_SPECTRA_UPLOAD_DELAY_SECONDS * 1000;

  await setDoc(requestRef(), {
    ...request,
    status: "resolved_pending_upload",
    rouletteColor: color,
    rouletteNumber: Number(number),
    nSpectra,
    resolveAt: now + delayMs,
    lastUpdated: now
  });
  scheduleResolve(now + delayMs);
}

/**
 * Atomically claims the pending request (status "resolved_pending_upload"
 * -> "generating") so at most one caller ever proceeds to actually generate
 * spectra, no matter how many pages/tabs independently decide it's due —
 * with ROULETTE_SPECTRA_UPLOAD_DELAY_SECONDS currently 0, the doc sits in
 * "resolved_pending_upload" for the whole generate+upload fetch (a second or
 * more, not an instant), and any second page's catchUpRoulette() (the
 * WhiteWhale dashboard tab, a reload of this same page, a second device)
 * sees the same "already due" state during that window. A plain getDoc()+
 * status check let two such callers both pass the check before either wrote
 * back, each independently calling generate_n_spectra and uploading a full
 * set of (different, since each draws its own random spectra) files under
 * the same filenames. Returns the claimed request's data, or null if
 * another caller already claimed (or completed/deleted) it first.
 */
async function claimRequest() {
  try {
    return await runTransaction(db, async (tx) => {
      const snap = await tx.get(requestRef());
      if (!snap.exists() || snap.data().status !== "resolved_pending_upload") return null;
      tx.update(requestRef(), { status: "generating", lastUpdated: Date.now() });
      return snap.data();
    });
  } catch (err) {
    console.error("Failed to claim LCMS spectra request", err);
    return null;
  }
}

async function resolveRequest() {
  const request = await claimRequest();
  if (!request) return;

  let filenames = [];
  let failedCount = 0;
  let requestFailed = false;
  if (request.nSpectra > 0) {
    try {
      const response = await fetch(TETHER_CONFIG.GENERATE_LCMS_SPECTRA_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          group: GROUP,
          workup: request.workup,
          stationId: request.stationId,
          stationLabel: request.stationLabel,
          filtrationNumber: request.filtrationNumber,
          sizeBins: request.sizeBins,
          volumeL: request.volumeL,
          depthM: request.depthM,
          xM: request.xM,
          yM: request.yM,
          nCells: request.nCells,
          nVesicles: request.nVesicles,
          nSpectra: request.nSpectra
        })
      });
      const rawResponse = await response.text();
      if (!response.ok) throw new Error(`Cloud Function HTTP ${response.status}: ${rawResponse.slice(0, 200)}`);
      const result = JSON.parse(rawResponse);
      filenames = result.filenames || [];
      // whale_generate_lcms_spectra retries each file's upload a couple of
      // times before giving up on it, and never lets one failed file abort
      // the rest of the batch — failedCount reflects any that still
      // couldn't be uploaded after those retries, not a reason to treat
      // the whole spin as a loss.
      failedCount = result.failedCount || 0;
    } catch (err) {
      // The fetch/Cloud-Function call itself failed outright (network
      // error, CORS, a crash before any response was sent) — nothing at
      // all is known to have uploaded.
      console.error(`LCMS spectra generation failed for ${GROUP}/${request.stationId}`, err);
      requestFailed = true;
      failedCount = request.nSpectra;
    }
  }

  await deleteDoc(requestRef());

  const adv = await getAdvanced();
  let log = adv?.statusLog || [];
  if (request.nSpectra <= 0) {
    log = [{ message: `Roulette spin failed (${request.rouletteColor} ${request.rouletteNumber}) — LCMS spectra instrument returned 0 spectra.`, at: Date.now() }, ...log].slice(0, 20);
  } else if (requestFailed) {
    log = [{ message: `LCMS spectra generation request failed after roulette spin ${request.rouletteColor} ${request.rouletteNumber} (${request.nSpectra} spectra expected, 0 uploaded).`, at: Date.now() }, ...log].slice(0, 20);
  } else if (failedCount > 0) {
    log = [{ message: `LCMS spectra analysis partially complete — ${filenames.length} of ${request.nSpectra} spectra uploaded, ${failedCount} failed (roulette: ${request.rouletteColor} ${request.rouletteNumber}).`, at: Date.now() }, ...log].slice(0, 20);
  } else {
    log = [{ message: `LCMS spectra analysis complete — ${filenames.length} spectra uploaded (roulette: ${request.rouletteColor} ${request.rouletteNumber}).`, at: Date.now() }, ...log].slice(0, 20);
  }

  await releaseOrContinueStation(adv?.sizeBinsUsed || [], log, request.stationLabel || request.stationId);
}

/** Resolves an already-due upload on page load (same catch-up pattern as
 * every other timer in this project), or reschedules it if it isn't due yet. */
export async function catchUpRoulette() {
  const request = await getPendingRouletteRequest();
  if (!request || request.status !== "resolved_pending_upload") return;

  if (Date.now() >= request.resolveAt) {
    await resolveRequest();
  } else {
    scheduleResolve(request.resolveAt);
  }
}
