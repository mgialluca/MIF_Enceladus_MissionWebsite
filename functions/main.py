# # Welcome to Cloud Functions for Firebase for Python!
# # To get started, simply uncomment the below code or create your own.
# # Deploy with `firebase deploy`

# from firebase_functions import https_fn
# from firebase_functions.options import set_global_options
# from firebase_admin import initialize_app

# # For cost control, you can set the maximum number of containers that can be
# # running at the same time. This helps mitigate the impact of unexpected
# # traffic spikes by instead downgrading performance. This limit is a per-function
# # limit. You can override the limit for each function using the max_instances
# # parameter in the decorator, e.g. @https_fn.on_request(max_instances=5).
# set_global_options(max_instances=10)

# # initialize_app()
# #
# #
# # @https_fn.on_request()
# # def on_request_example(req: https_fn.Request) -> https_fn.Response:
# #     return https_fn.Response("Hello world!")

import io
import csv
import json
import time
from datetime import datetime, timezone
from firebase_functions import https_fn, options
from firebase_admin import initialize_app, firestore
import google.auth
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

import sort_particles_flow_cytometer as flowcyt
import instrument_concentrations
import lcms_spectra
import incubations
import ctd_ph

initialize_app()

# Drive folder IDs per group — paste in the real IDs from Step 2A.
GROUP_DRIVE_FOLDERS = {
    "HIVE": "1t5C7viVVWv7gAUc8p5PdAdKtjw-ABK7D",
    "WhiteWhale": "1DqkT7cZ_ONiMgpL4GEPwoGJ_wPBwT-4f",
}


def _build_file_header(mission, instrument, x, y, z, volume_ml, sample_type, method_file="method file"):
    """Metadata comment lines every data file gets from now on, so any file —
    regardless of instrument — can be traced back to what/where/how much.
    Prepend this to a file's content before uploading."""
    lines = [
        f"# Mission: {mission}",
        f"# Instrument: {instrument}",
        f"# X (m): {x}",
        f"# Y (m): {y}",
        f"# Depth Z (m): {z}",
        f"# Water Volume (mL): {volume_ml}",
        f"# Sample Type: {sample_type}",
        f"# Method File: {method_file}",
    ]
    return "\n".join(lines) + "\n"


def _concentration_rows_to_csv(rows):
    """Formats instrument_concentrations.generate_report_rows()'s
    (parameter, value_or_'Tr') tuples into the body of a real concentration
    data file. Shared by both HIVE's and WhiteWhale's analysis handlers."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Parameter", "Concentration_mol_per_L"])
    for parameter, value in rows:
        writer.writerow([parameter, value])
    return buffer.getvalue()


def generate_ctd_csv(x, y, z):
    """Real CTD-pH reading for this box — see ctd_ph.ctd_point(). Replaces
    the old generate_placeholder_csv, which just echoed x/y/z back."""
    reading = ctd_ph.ctd_point(x, y, z)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["x", "y", "z", "Pressure_bar", "Temperature_C", "Salinity_psu", "pH"])
    writer.writerow([x, y, z, reading["pressureBar"], reading["temperatureC"],
                      reading["salinityPsu"], reading["pH"]])
    return buffer.getvalue()


def get_next_version_suffix(group, box_id):
    """Uses Firestore as an atomic counter so repeated visits to the same box
    get _V2, _V3, etc. First visit has no suffix."""
    db = firestore.client()
    doc_ref = db.collection("groups").document(group).collection("boxVisits").document(box_id)

    @firestore.transactional
    def update_in_transaction(transaction):
        snapshot = doc_ref.get(transaction=transaction)
        current_count = snapshot.get("visitCount") if snapshot.exists else 0
        new_count = current_count + 1
        transaction.set(doc_ref, {"visitCount": new_count}, merge=True)
        return new_count

    transaction = db.transaction()
    return update_in_transaction(transaction)


def upload_to_drive(folder_id, filename, file_content, mimetype="text/csv"):
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive"])
    drive_service = build("drive", "v3", credentials=credentials)

    file_metadata = {"name": filename, "parents": [folder_id]}
    media = MediaIoBaseUpload(
        io.BytesIO(file_content.encode("utf-8")), mimetype=mimetype
    )
    uploaded = drive_service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id",
        supportsAllDrives=True  # required for Shared Drive uploads
    ).execute()
    return uploaded.get("id")


def upload_to_drive_with_retries(folder_id, filename, file_content, mimetype="text/csv", attempts=3):
    """upload_to_drive, retrying transient failures (rate limiting, a dropped
    connection) a couple of times before giving up — added after a batch
    upload (whale_generate_lcms_spectra) hit one failed file partway through
    and the single unretried exception aborted the ENTIRE batch, discarding
    every file not yet attempted even though most had already uploaded fine.
    Raises the last exception if every attempt fails."""
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            return upload_to_drive(folder_id, filename, file_content, mimetype=mimetype)
        except Exception as err:  # noqa: BLE001 - deliberately broad, see docstring
            last_error = err
            if attempt < attempts:
                time.sleep(attempt)  # 1s, 2s, ... brief backoff before retrying
    raise last_error


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_collect_basic_data_sample(req: https_fn.Request) -> https_fn.Response:
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group")
    x, y, z = data.get("x"), data.get("y"), data.get("z")

    if group not in GROUP_DRIVE_FOLDERS:
        return https_fn.Response(f"Unknown group: {group}", status=400)
    if x is None or y is None or z is None:
        return https_fn.Response("Missing coordinates", status=400)

    box_id = f"X{x}_Y{y}_Z{z}"
    version = get_next_version_suffix(group, box_id)
    suffix = "" if version == 1 else f"_V{version}"
    filename = f"{box_id}{suffix}.csv"

    # In-situ data collection (automatic, on arrival) is technically the
    # CTD-pH instrument on both missions — see whale_collect_basic_data_sample.
    header = _build_file_header(
        mission=group, instrument="CTD-pH",
        x=x, y=y, z=z, volume_ml="N/A", sample_type="bulk"
    )
    csv_content = header + generate_ctd_csv(x, y, z)
    file_id = upload_to_drive(GROUP_DRIVE_FOLDERS[group], filename, csv_content)

    return https_fn.Response(
        json.dumps({"status": "ok", "filename": filename, "driveFileId": file_id}),
        status=200,
        content_type="application/json",
    )


# ======================================================================
# HIVE base station — advanced sample analysis, one Cloud Function per
# instrument: ICP-MS, CE-LIF, GCMS (+ its "GCMS Derivatized"/"GCMS
# AAChirality" modes — a mode IS its own instrument on the backend, see
# js/games/hive-drone-explorer/config.js's INSTRUMENT_MODES), GC-BID, CRDS,
# IC, and TOC/DOC Analyzer all share _handle_analysis_request below (each
# stays its own deployable function since real behavior can still differ
# per instrument). Most of these now report REAL concentration data — see
# instrument_concentrations.py, built from the per-parcel spreadsheets in
# functions/data_bounds/ — whenever instrument_has_concentration_data()
# says so; GCMS AAChirality and CRDS have no in-scope rows there (chirality/
# isotope ratios, no rows at all) and stay on the old echo-the-inputs
# placeholder path. FC (Flow Cytometer) is handled entirely separately — see
# hive_analyze_sample_fc below, which has its own real per-event science
# model — and Incubation has its own carousel pipeline
# (hive_generate_incubation_tray, below); neither goes through
# _handle_analysis_request at all.
# ======================================================================

def _analysis_sample_number(drone_id):
    """Firestore atomic counter, one per drone, shared across all instruments —
    so HIVE-07's analyses are always HIVE-07_Analysis1, _Analysis2, ..."""
    db = firestore.client()
    doc_ref = (
        db.collection("groups").document("HIVE")
        .collection("analysisSamples").document(drone_id)
    )

    @firestore.transactional
    def update_in_transaction(transaction):
        snapshot = doc_ref.get(transaction=transaction)
        current = snapshot.get("sampleCount") if snapshot.exists else 0
        new_count = current + 1
        transaction.set(doc_ref, {"sampleCount": new_count}, merge=True)
        return new_count

    transaction = db.transaction()
    return update_in_transaction(transaction)


# Every HIVE sample is analyzed bulk now — no pre-filtration step. Minimum
# volume for ANY instrument; FC additionally has its own maximum. Must match
# MIN_ANALYSIS_VOLUME_L / FC_MAX_VOLUME_L in
# js/games/hive-drone-explorer/config.js by hand.
MIN_ANALYSIS_VOLUME_L = 0.001
FC_MAX_VOLUME_L = 0.001


def _generate_analysis_file(instrument, drone_id, volume_l, origin):
    """Placeholder data generator for whichever instruments
    instrument_has_concentration_data() says have no real reporting yet
    (GCMS AAChirality, CRDS) — just echoes the received inputs."""
    lines = [
        f"Instrument: {instrument}",
        f"Drone: {drone_id}",
        f"Sample volume analyzed (L): {volume_l}",
        f"Origin position (m): x={origin.get('x')}, y={origin.get('y')}, z={origin.get('z')}",
        f"Analyzed (UTC): {datetime.now(timezone.utc).isoformat()}",
    ]
    return "\n".join(lines) + "\n"


def _handle_analysis_request(req, instrument):
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group", "HIVE")
    if group != "HIVE":
        return https_fn.Response(f"Unknown group for base station analysis: {group}", status=400)

    drone_id = data.get("droneId")
    volume_l = data.get("volumeL")
    origin = data.get("originPosition") or {}

    if not drone_id:
        return https_fn.Response("Missing droneId", status=400)
    if volume_l is None:
        return https_fn.Response("Missing volumeL", status=400)
    if volume_l < MIN_ANALYSIS_VOLUME_L - 1e-9:
        return https_fn.Response(
            f"Sample volume must be at least {MIN_ANALYSIS_VOLUME_L * 1000:g} mL.", status=400
        )

    sample_number = _analysis_sample_number(drone_id)
    instrument_stem = "".join(ch for ch in instrument if ch.isalnum())
    x_m, y_m, z_m = origin.get('x', 0), origin.get('y', 0), origin.get('z', 0)

    if instrument_concentrations.instrument_has_concentration_data("HIVE", instrument):
        # HIVE always measures bulk water (no FACS step) — every
        # concentration-capable instrument uses the bulk-water formula.
        rows = instrument_concentrations.generate_report_rows(
            "HIVE", instrument, x_m, y_m, z_m, sample_volume_l=volume_l
        )
        filename = f"{drone_id}_Analysis{sample_number}_{instrument_stem}.csv"
        header = _build_file_header(
            mission="HIVE", instrument=instrument,
            x=x_m, y=y_m, z=z_m, volume_ml=volume_l * 1000, sample_type="bulk"
        )
        content = header + _concentration_rows_to_csv(rows)
        file_id = upload_to_drive(
            GROUP_DRIVE_FOLDERS["HIVE"], filename, content, mimetype="text/csv"
        )
    else:
        filename = f"{drone_id}_Analysis{sample_number}_{instrument_stem}.txt"
        content = _generate_analysis_file(instrument, drone_id, volume_l, origin)
        file_id = upload_to_drive(
            GROUP_DRIVE_FOLDERS["HIVE"], filename, content, mimetype="text/plain"
        )

    return https_fn.Response(
        json.dumps({
            "status": "ok",
            "filename": filename,
            "driveFileId": file_id,
            "sampleNumber": sample_number,
            "receivedInputs": {
                "instrument": instrument,
                "droneId": drone_id,
                "volumeL": volume_l,
                "originPosition": origin,
            },
        }),
        status=200,
        content_type="application/json",
    )


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_icpms(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "ICP-MS")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_celif(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "CE-LIF")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_gcms(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "GCMS")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_gcms_derivatized(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "GCMS Derivatized")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_gcms_aachirality(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "GCMS AAChirality")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_gcbid(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "GC-BID")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_crds(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "CRDS")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_ic(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "IC")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_tocdoc(req: https_fn.Request) -> https_fn.Response:
    return _handle_analysis_request(req, "TOC/DOC Analyzer")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_analyze_sample_fc(req: https_fn.Request) -> https_fn.Response:
    """HIVE's Flow Cytometer — the exact same real per-event science model
    WhiteWhale's whale_flow_cytometer_sample uses (sort_particles_flow_
    cytometer.py), just at the drone's own sample origin (x, y, z) instead of
    a fixed station location. Restricted to <= FC_MAX_VOLUME_L (1 mL) —
    enforced client-side too, but re-checked here regardless."""
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group", "HIVE")
    if group != "HIVE":
        return https_fn.Response(f"Unknown group for flow cytometry: {group}", status=400)

    drone_id = data.get("droneId")
    volume_l = data.get("volumeL")
    origin = data.get("originPosition") or {}

    if not drone_id:
        return https_fn.Response("Missing droneId", status=400)
    if volume_l is None:
        return https_fn.Response("Missing volumeL", status=400)
    if volume_l < MIN_ANALYSIS_VOLUME_L - 1e-9:
        return https_fn.Response(
            f"Sample volume must be at least {MIN_ANALYSIS_VOLUME_L * 1000:g} mL.", status=400
        )
    if volume_l > FC_MAX_VOLUME_L + 1e-9:
        return https_fn.Response(
            f"Flow Cytometry (FC) is restricted to {FC_MAX_VOLUME_L * 1000:g} mL samples.", status=400
        )

    x_m = origin.get("x", 0)
    y_m = origin.get("y", 0)
    z_m = origin.get("z", 0)
    volume_ml = volume_l * 1000

    sample_number = _analysis_sample_number(drone_id)
    filename = f"{drone_id}_Analysis{sample_number}_FC.csv"

    df = flowcyt.generate_parcel_data(x_m, y_m, z_m, sample_volume_ml=volume_ml)
    visible = flowcyt.player_visible_csv(df)

    header = _build_file_header(
        mission="HIVE", instrument="Flow Cytometer",
        x=x_m, y=y_m, z=z_m, volume_ml=volume_ml, sample_type="bulk"
    )
    content = header + visible.to_csv(index=False)
    file_id = upload_to_drive(
        GROUP_DRIVE_FOLDERS["HIVE"], filename, content, mimetype="text/csv"
    )

    return https_fn.Response(
        json.dumps({
            "status": "ok",
            "filename": filename,
            "driveFileId": file_id,
            "sampleNumber": sample_number,
        }),
        status=200,
        content_type="application/json",
    )


# ======================================================================
# Incubations carousel (both missions) — 5 trays x 12 vials, 15 mL/vial.
# Replaces the old single-reagent/single-volume Incubation(s) placeholder
# path entirely: the carousel UI (base-station-engine.js /
# advanced-station-engine.js) collects all 12 vials' reagent/control-type/
# temperature/duration, waits for the IncubationsAdmin role to record a
# success/failure per vial, then calls one of the two functions below (once
# both the lock timer AND the admin recording are done — see each engine's
# resolveTray()) to build and upload all 12 files in one shot. The actual
# file-selection/truncation/noise logic lives in incubations.py; this is
# just the per-mission request/response plumbing + Drive upload, mirroring
# whale_generate_lcms_spectra's shape.
# ======================================================================

def _build_incubation_vial_file(mission, x, y, z, tray_index, vial_index, vial, selected_particle_bins=None):
    """vial: {reagent, controlType, temperatureC, durationMinutes, outcome
    (the recorded IncubationsAdmin call)}. selected_particle_bins is the
    TRAY's own choice (one selection shared by all 12 vials) — WhiteWhale
    only; always None for HIVE, which has no FACS bucket model at all.
    Returns (filename_tag, content, mimetype, suppressed) — neither the
    filename nor the content ever mentions success/failure, so a
    participant reading Drive can't infer it; suppressed=True means the
    caller should skip uploading anything at all for this vial (an
    IncubationsAdmin-recorded "failed", see incubations.generate_vial_output)."""
    reagent = vial["reagent"]
    control_type = vial["controlType"]
    temperature_c = vial["temperatureC"]
    duration_minutes = vial["durationMinutes"]
    recorded_outcome = vial["outcome"]

    outcome, df, note, suppressed = incubations.generate_vial_output(
        control_type, recorded_outcome, reagent, temperature_c, duration_minutes,
        x, y, z, selected_particle_bins=selected_particle_bins
    )
    if suppressed:
        return None, None, None, True

    header = _build_file_header(
        mission=mission, instrument="Incubations",
        x=x, y=y, z=z, volume_ml=incubations.VIAL_VOLUME_ML, sample_type="bulk"
    )
    extra_header = (
        f"# Reagent: {reagent}\n"
        f"# Control Type: {control_type}\n"
        f"# Requested Temperature (C): {temperature_c}\n"
        f"# Requested Duration (min): {duration_minutes}\n"
    )
    reagent_stem = "".join(ch for ch in reagent if ch.isalnum())
    tag = f"Tray{tray_index}_Vial{vial_index}_{reagent_stem}_{control_type}"

    if df is None:
        content = header + extra_header + f"# {note}\n"
        return tag, content, "text/plain", False

    content = header + extra_header + df.to_csv(index=False)
    return tag, content, "text/csv", False


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def hive_generate_incubation_tray(req: https_fn.Request) -> https_fn.Response:
    """Builds and uploads all 12 of one tray's vial result files in one
    call, once base-station-engine.js's resolveTray() has confirmed both the
    lock timer elapsed and IncubationsAdmin recorded every vial's outcome.
    No selectedParticleBins here — HIVE has no FACS/bucket model, so every
    vial's bottom-3-bucket check is simply skipped (see incubations.py)."""
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group", "HIVE")
    if group != "HIVE":
        return https_fn.Response(f"Unknown group for incubations: {group}", status=400)

    drone_id = data.get("droneId")
    origin = data.get("originPosition") or {}
    tray_index = data.get("trayIndex")
    vials = data.get("vials") or []

    if not drone_id:
        return https_fn.Response("Missing droneId", status=400)
    if not vials:
        return https_fn.Response("Missing vials", status=400)

    x_m, y_m, z_m = origin.get("x", 0), origin.get("y", 0), origin.get("z", 0)

    results = []
    for vial_index, vial in enumerate(vials, start=1):
        tag, content, mimetype, suppressed = _build_incubation_vial_file(
            "HIVE", x_m, y_m, z_m, tray_index, vial_index, vial
        )
        if suppressed:
            continue  # IncubationsAdmin recorded "failed" for this vial — no file at all
        ext = "csv" if mimetype == "text/csv" else "txt"
        filename = f"{drone_id}_Incubation_{tag}.{ext}"
        try:
            file_id = upload_to_drive_with_retries(GROUP_DRIVE_FOLDERS["HIVE"], filename, content, mimetype=mimetype)
            results.append({"filename": filename, "driveFileId": file_id})
        except Exception as err:  # noqa: BLE001 - log and continue, same pattern as whale_generate_lcms_spectra
            print(f"Incubation vial upload failed for {filename}: {err}")
            results.append({"filename": filename, "failed": True})

    return https_fn.Response(
        json.dumps({"status": "ok", "vials": results}),
        status=200,
        content_type="application/json",
    )


# ======================================================================
# WhiteWhale tether game — station sample collection.
# Deliberately SEPARATE from hive_collect_basic_data_sample above: different
# file format, different naming, WhiteWhale Drive folder only, its own
# Firestore counter.
# ======================================================================

def generate_ctd_station_file(station_label, sample_number, depth_m, x_m, y_m):
    """Real CTD-pH reading for this station sample — see
    ctd_ph.ctd_point(). Replaces the old generate_placeholder_station_file,
    which only echoed station/depth metadata back."""
    reading = ctd_ph.ctd_point(x_m, y_m, depth_m)
    lines = [
        f"Station: {station_label}",
        f"Sample number: {sample_number}",
        f"Assigned depth (m): {depth_m}",
        f"Collected (UTC): {datetime.now(timezone.utc).isoformat()}",
        f"Pressure (bar): {reading['pressureBar']}",
        f"Temperature (C): {reading['temperatureC']}",
        f"Salinity (psu): {reading['salinityPsu']}",
        f"pH: {reading['pH']}",
    ]
    return "\n".join(lines) + "\n"


def get_next_station_sample_number(group, station_id):
    """Firestore atomic counter so repeated collections at one station get
    _Sample1, _Sample2, ... even under concurrent presses."""
    db = firestore.client()
    doc_ref = (
        db.collection("groups").document(group)
        .collection("stationSamples").document(station_id)
    )

    @firestore.transactional
    def update_in_transaction(transaction):
        snapshot = doc_ref.get(transaction=transaction)
        current = snapshot.get("sampleCount") if snapshot.exists else 0
        new_count = current + 1
        transaction.set(doc_ref, {"sampleCount": new_count}, merge=True)
        return new_count

    transaction = db.transaction()
    return update_in_transaction(transaction)


def _whale_station_stem(station_label, station_id):
    """"Station 3" -> "Station3"; falls back to the raw id if no digits present.
    Shared by every WhiteWhale file-naming Cloud Function."""
    digits = "".join(ch for ch in str(station_label) if ch.isdigit())
    return f"Station{digits}" if digits else str(station_id)


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_collect_basic_data_sample(req: https_fn.Request) -> https_fn.Response:
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group")
    station_id = data.get("stationId")
    station_label = data.get("stationLabel") or station_id
    depth_m = data.get("depthM")
    x_m = data.get("xM", 0)
    y_m = data.get("yM", 0)

    if group not in GROUP_DRIVE_FOLDERS:
        return https_fn.Response(f"Unknown group: {group}", status=400)
    if not station_id:
        return https_fn.Response("Missing stationId", status=400)

    sample_number = get_next_station_sample_number(group, station_id)
    filename = f"{_whale_station_stem(station_label, station_id)}_Sample{sample_number}.txt"

    # In-situ data collection (the "Collect Sample" button, before any
    # filtering) is technically the CTD-pH instrument on both missions — see
    # hive_collect_basic_data_sample.
    header = _build_file_header(
        mission="White Whale", instrument="CTD-pH",
        x=x_m, y=y_m, z=depth_m, volume_ml="N/A", sample_type="bulk"
    )
    content = header + generate_ctd_station_file(station_label, sample_number, depth_m, x_m, y_m)
    file_id = upload_to_drive(
        GROUP_DRIVE_FOLDERS[group], filename, content, mimetype="text/plain"
    )

    return https_fn.Response(
        json.dumps({
            "status": "ok",
            "filename": filename,
            "driveFileId": file_id,
            "sampleNumber": sample_number,
        }),
        status=200,
        content_type="application/json",
    )


# ======================================================================
# WhiteWhale advanced data collection — Flow Cytometer, FACS, and one Cloud
# Function per instrument: ICP-MS, TC/TN Analyzer, LCMS (+ its "LCMS spectra"
# mode), GCMS (+ its "GCMS Derivatized" mode — a mode IS its own instrument
# on the backend, see js/games/whitewhale-tether/config.js's
# INSTRUMENT_MODES), TOC/DOC Analyzer, IC, and Incubations.
# Every filtration run goes through two stages: the first 1 mL through the
# Flow Cytometer (full per-event spreadsheet, the real science model in
# sort_particles_flow_cytometer.py), then the rest through FACS (bin totals
# only, no event cap). Both share one filtration-number counter so their
# files tag back to the same run. Each instrument analysis is its own
# deployable function sharing one request handler, mirroring HIVE's
# base-station setup. Most instruments now report REAL concentration data
# (instrument_concentrations.py) whenever instrument_has_concentration_data()
# says so — "Dissolved Water Fraction" uses the bulk-water formula (and
# floods out any other bucket selected alongside it); specific size buckets
# use the particle formula against the REAL FACS-sorted counts
# (facsBinTotals in the request body). LCMS spectra and Incubations never
# reach this handler at all — see whale_generate_lcms_spectra and
# whale_generate_incubation_tray below.
#
# WhiteWhale's station x,y is the tether's own confirmed drop location
# (tetherX/tetherY, set on the "Seafloor Scan" tab) — every call here reads
# it from the request body (xM/yM), supplied by the client.
# ======================================================================

def _next_whale_filtration_number(station_id):
    """Firestore atomic counter, one per station, shared across all
    filtration runs — claimed once by whale_flow_cytometer_sample per run,
    then passed along to tag the FACS file and every downstream size-bin
    analysis for that same batch."""
    db = firestore.client()
    doc_ref = (
        db.collection("groups").document("WhiteWhale")
        .collection("filtrationSamples").document(station_id)
    )

    @firestore.transactional
    def update_in_transaction(transaction):
        snapshot = doc_ref.get(transaction=transaction)
        current = snapshot.get("sampleCount") if snapshot.exists else 0
        new_count = current + 1
        transaction.set(doc_ref, {"sampleCount": new_count}, merge=True)
        return new_count

    transaction = db.transaction()
    return update_in_transaction(transaction)


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_flow_cytometer_sample(req: https_fn.Request) -> https_fn.Response:
    """The first 1 mL of every filtration run, always — the real per-event
    science model, capped at flowcyt.TARGET_MAX_EVENTS. Claims this run's
    filtration number; the FACS call and every analysis call reuse it."""
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group", "WhiteWhale")
    if group != "WhiteWhale":
        return https_fn.Response(f"Unknown group for flow cytometry: {group}", status=400)

    station_id = data.get("stationId")
    station_label = data.get("stationLabel") or station_id
    depth_m = data.get("depthM")
    x_m = data.get("xM", 0)
    y_m = data.get("yM", 0)

    if not station_id:
        return https_fn.Response("Missing stationId", status=400)
    if depth_m is None:
        return https_fn.Response("Missing depthM", status=400)

    filtration_number = _next_whale_filtration_number(station_id)
    filename = f"{_whale_station_stem(station_label, station_id)}_Filtration{filtration_number}_FlowCytometer.csv"

    df = flowcyt.generate_parcel_data(x_m, y_m, depth_m, sample_volume_ml=1.0)
    visible = flowcyt.player_visible_csv(df)

    header = _build_file_header(
        mission="White Whale", instrument="Flow Cytometer",
        x=x_m, y=y_m, z=depth_m, volume_ml=1.0, sample_type="bulk"
    )
    content = header + visible.to_csv(index=False)
    file_id = upload_to_drive(GROUP_DRIVE_FOLDERS["WhiteWhale"], filename, content, mimetype="text/csv")

    return https_fn.Response(
        json.dumps({
            "status": "ok",
            "filename": filename,
            "driveFileId": file_id,
            "filtrationNumber": filtration_number,
        }),
        status=200,
        content_type="application/json",
    )


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_facs_sample(req: https_fn.Request) -> https_fn.Response:
    """The rest of a filtration run, after the first 1 mL — bin totals only,
    uncapped. The totals include the first mL's own true count (not the
    capped spreadsheet's count), so this file reports the whole sample."""
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group", "WhiteWhale")
    if group != "WhiteWhale":
        return https_fn.Response(f"Unknown group for FACS: {group}", status=400)

    station_id = data.get("stationId")
    station_label = data.get("stationLabel") or station_id
    filtration_number = data.get("filtrationNumber")
    total_volume_ml = data.get("totalVolumeMl")
    depth_m = data.get("depthM")
    x_m = data.get("xM", 0)
    y_m = data.get("yM", 0)

    if not station_id:
        return https_fn.Response("Missing stationId", status=400)
    if total_volume_ml is None:
        return https_fn.Response("Missing totalVolumeMl", status=400)
    if depth_m is None:
        return https_fn.Response("Missing depthM", status=400)

    first_ml = min(1.0, total_volume_ml)
    remaining_ml = max(0.0, total_volume_ml - 1.0)
    split_first = flowcyt.uncapped_bin_totals(x_m, y_m, depth_m, first_ml)
    split_rest = flowcyt.uncapped_bin_totals(x_m, y_m, depth_m, remaining_ml)
    bin_totals = {b: split_first["combined"][b] + split_rest["combined"][b] for b in split_first["combined"]}
    # Cell/vesicle breakdown of the SAME draw that produced bin_totals — stored
    # alongside it so LCMS Spectra (added later) can read a particle-count
    # input that's guaranteed to sum back to what's already shown on the bin
    # buttons, rather than taking a fresh, inconsistent draw of its own.
    cell_totals = {b: split_first["cells"][b] + split_rest["cells"][b] for b in split_first["cells"]}
    vesicle_totals = {b: split_first["vesicles"][b] + split_rest["vesicles"][b] for b in split_first["vesicles"]}

    filename = f"{_whale_station_stem(station_label, station_id)}_Filtration{filtration_number}_FACS.csv"

    header = _build_file_header(
        mission="White Whale", instrument="FACS",
        x=x_m, y=y_m, z=depth_m, volume_ml=total_volume_ml, sample_type="bulk"
    )
    rows = "Size_Bin,Particle_Count\n" + "\n".join(f"{b},{c}" for b, c in bin_totals.items())
    content = header + rows + "\n"
    file_id = upload_to_drive(GROUP_DRIVE_FOLDERS["WhiteWhale"], filename, content, mimetype="text/csv")

    return https_fn.Response(
        json.dumps({
            "status": "ok",
            "filename": filename,
            "driveFileId": file_id,
            "binTotals": bin_totals,
            "cellBinTotals": cell_totals,
            "vesicleBinTotals": vesicle_totals,
        }),
        status=200,
        content_type="application/json",
    )


def _generate_whale_analysis_file(instrument, station_id, filtration_number, size_bins, volume_l, depth_m):
    """Placeholder data generator for whichever instruments
    instrument_has_concentration_data() says have no real reporting yet —
    currently none of WhiteWhale's instruments (every one has real
    concentration data now that FTIR Spectra is gone), kept as a fallback
    for any future instrument added without spreadsheet rows yet. Just
    echoes the received inputs."""
    lines = [
        f"Instrument: {instrument}",
        f"Station: {station_id}",
        f"Filtration number: {filtration_number}",
        f"Size bin(s): {', '.join(size_bins)}",
        f"Volume filtered (L): {volume_l}",
        f"Station depth (m): {depth_m}",
        f"Analyzed (UTC): {datetime.now(timezone.utc).isoformat()}",
    ]
    return "\n".join(lines) + "\n"


# Website size-bin id -> sort_particles_flow_cytometer-style bin name. Must
# match the `particleBin` field on each entry of TETHER_CONFIG.SIZE_BINS in
# js/games/whitewhale-tether/config.js — every bin but "lt0.5um" happens to
# already equal its own particleBin string. "dissolved" has no particleBin
# (it isn't a real size bucket) and is left unchanged by .get()'s fallback.
_WEBSITE_BIN_TO_PARTICLE_BIN = {"lt0.5um": "<0.5um"}


def _handle_whale_analysis_request(req, instrument):
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group", "WhiteWhale")
    if group != "WhiteWhale":
        return https_fn.Response(f"Unknown group for advanced analysis: {group}", status=400)

    station_id = data.get("stationId")
    station_label = data.get("stationLabel") or station_id
    filtration_number = data.get("filtrationNumber")
    size_bins = data.get("sizeBins")
    volume_l = data.get("volumeL")
    depth_m = data.get("depthM")
    x_m = data.get("xM", 0)
    y_m = data.get("yM", 0)
    facs_bin_totals = data.get("facsBinTotals") or {}

    if not station_id:
        return https_fn.Response("Missing stationId", status=400)
    if not size_bins or not isinstance(size_bins, list):
        return https_fn.Response("Missing sizeBins (expected a non-empty list)", status=400)

    name_stem = _whale_station_stem(station_label, station_id)
    instrument_stem = "".join(ch for ch in instrument if ch.isalnum())
    bins_stem = "+".join(size_bins)

    # "Dissolved Water Fraction" floods out any other bucket selected
    # alongside it (see instrument_concentrations.generate_report_rows), so
    # the sample is a dissolved reading whenever it's present at all.
    sample_type = "dissolved" if "dissolved" in size_bins else "size bin"

    if instrument_concentrations.instrument_has_concentration_data("WhiteWhale", instrument):
        particle_bins = [_WEBSITE_BIN_TO_PARTICLE_BIN.get(b, b) for b in size_bins]
        n_particles_by_bin = {
            b: facs_bin_totals.get(b, 0) for b in particle_bins if b != "dissolved"
        }
        rows = instrument_concentrations.generate_report_rows(
            "WhiteWhale", instrument, x_m, y_m, depth_m,
            sample_volume_l=volume_l, selected_bins=particle_bins,
            n_particles_by_bin=n_particles_by_bin
        )
        filename = f"{name_stem}_Filtration{filtration_number}_{bins_stem}_{instrument_stem}.csv"
        header = _build_file_header(
            mission="White Whale", instrument=instrument,
            x=x_m, y=y_m, z=depth_m, volume_ml=(volume_l or 0) * 1000, sample_type=sample_type
        )
        content = header + _concentration_rows_to_csv(rows)
        file_id = upload_to_drive(
            GROUP_DRIVE_FOLDERS["WhiteWhale"], filename, content, mimetype="text/csv"
        )
    else:
        filename = f"{name_stem}_Filtration{filtration_number}_{bins_stem}_{instrument_stem}.txt"
        header = _build_file_header(
            mission="White Whale", instrument=instrument,
            x=x_m, y=y_m, z=depth_m, volume_ml=(volume_l or 0) * 1000, sample_type=sample_type
        )
        body = _generate_whale_analysis_file(
            instrument, station_id, filtration_number, size_bins, volume_l, depth_m
        )
        content = header + body
        file_id = upload_to_drive(
            GROUP_DRIVE_FOLDERS["WhiteWhale"], filename, content, mimetype="text/plain"
        )

    return https_fn.Response(
        json.dumps({
            "status": "ok",
            "filename": filename,
            "driveFileId": file_id,
            "receivedInputs": {
                "instrument": instrument,
                "stationId": station_id,
                "filtrationNumber": filtration_number,
                "sizeBins": size_bins,
                "volumeL": volume_l,
                "depthM": depth_m,
            },
        }),
        status=200,
        content_type="application/json",
    )


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_analyze_sample_icpms(req: https_fn.Request) -> https_fn.Response:
    return _handle_whale_analysis_request(req, "ICP-MS")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_analyze_sample_tctn(req: https_fn.Request) -> https_fn.Response:
    return _handle_whale_analysis_request(req, "TC/TN Analyzer")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_analyze_sample_lcms(req: https_fn.Request) -> https_fn.Response:
    return _handle_whale_analysis_request(req, "LCMS")


# ======================================================================
# WhiteWhale LCMS Spectra -> Roulette Table pipeline. "LCMS spectra" is an
# LCMS mode like any other (INSTRUMENT_MODES in config.js), but it's the one
# instrument whose real analysis doesn't happen on a timer at all, and so has
# no whale_analyze_sample_lcms_spectra-style wrapper around
# _handle_whale_analysis_request: "Analyze Sample" just queues a pending
# request (groups/WhiteWhale/lcmsSpectraRequest/state, written by
# advanced-station-engine.js's startAnalysis()) and tells the player to walk
# to the physical Roulette Table. Only RouletteWench's page writes a result
# into that doc; this function is what roulette-engine.js calls afterward
# (after TETHER_CONFIG.ROULETTE_SPECTRA_UPLOAD_DELAY_SECONDS, currently 0) to
# actually generate and upload however many spectra the spin earned.
# ======================================================================

def _lcms_spectra_usage_ref():
    """One doc, WhiteWhale-wide: persistent per-pool 'already used this
    session' filename lists (lcms_spectra.draw_filename's used_tracking),
    so a team is never handed the same real spectrum twice while a fresh
    one is still available in that pool."""
    return (
        firestore.client().collection("groups").document("WhiteWhale")
        .collection("lcmsSpectraUsage").document("state")
    )


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_generate_lcms_spectra(req: https_fn.Request) -> https_fn.Response:
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group", "WhiteWhale")
    if group != "WhiteWhale":
        return https_fn.Response(f"Unknown group for LCMS spectra: {group}", status=400)

    workup = data.get("workup")
    if workup not in ("Peptides", "Lipids"):
        return https_fn.Response("workup must be 'Peptides' or 'Lipids'", status=400)

    n_spectra = data.get("nSpectra", 0)
    station_id = data.get("stationId")
    station_label = data.get("stationLabel") or station_id
    filtration_number = data.get("filtrationNumber")
    size_bins = data.get("sizeBins") or []
    volume_l = data.get("volumeL")
    depth_m = data.get("depthM", 0)
    x_m = data.get("xM", 0)
    y_m = data.get("yM", 0)
    n_cells = data.get("nCells", 0)
    n_vesicles = data.get("nVesicles", 0)

    if not n_spectra:
        return https_fn.Response(
            json.dumps({"status": "ok", "filenames": []}), status=200, content_type="application/json"
        )

    usage_ref = _lcms_spectra_usage_ref()
    snapshot = usage_ref.get()
    used_tracking = snapshot.to_dict() if snapshot.exists else {}

    spectra = lcms_spectra.generate_n_spectra(
        workup, x_m, y_m, depth_m, n_cells, n_vesicles, n_spectra, size_bins, used_tracking
    )
    usage_ref.set(used_tracking, merge=True)

    name_stem = _whale_station_stem(station_label, station_id)
    bins_stem = "+".join(size_bins)
    filenames = []
    failed_count = 0
    # One file's upload failing (even after upload_to_drive_with_retries'
    # own retries) must not discard every OTHER spectrum in this batch —
    # keep going and report back exactly how many made it, instead of
    # letting a single exception abort the whole request.
    for i, (header_lines, mz, relabund, _category) in enumerate(spectra, start=1):
        filename = f"{name_stem}_Filtration{filtration_number}_{bins_stem}_LCMSSpectra_{workup}_{i}.csv"
        header = _build_file_header(
            mission="White Whale", instrument="LCMS spectra",
            x=x_m, y=y_m, z=depth_m, volume_ml=(volume_l or 0) * 1000, sample_type="size bin"
        )
        extra_header = "\n".join(header_lines) + "\n"
        rows = "mz,Rel. Abundance\n" + "\n".join(f"{m:.5f},{r:.5f}" for m, r in zip(mz, relabund))
        content = header + extra_header + rows + "\n"
        try:
            file_id = upload_to_drive_with_retries(
                GROUP_DRIVE_FOLDERS["WhiteWhale"], filename, content, mimetype="text/csv"
            )
            filenames.append({"filename": filename, "driveFileId": file_id})
        except Exception as err:  # noqa: BLE001 - log and continue, see comment above
            print(f"LCMS spectra upload failed for {filename} after retries: {err}")
            failed_count += 1

    return https_fn.Response(
        json.dumps({"status": "ok", "filenames": filenames, "failedCount": failed_count}),
        status=200,
        content_type="application/json",
    )


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_analyze_sample_gcms(req: https_fn.Request) -> https_fn.Response:
    return _handle_whale_analysis_request(req, "GCMS")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_analyze_sample_gcms_derivatized(req: https_fn.Request) -> https_fn.Response:
    return _handle_whale_analysis_request(req, "GCMS Derivatized")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_analyze_sample_tocdoc(req: https_fn.Request) -> https_fn.Response:
    return _handle_whale_analysis_request(req, "TOC/DOC Analyzer")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_analyze_sample_ic(req: https_fn.Request) -> https_fn.Response:
    return _handle_whale_analysis_request(req, "IC")


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def whale_generate_incubation_tray(req: https_fn.Request) -> https_fn.Response:
    """WhiteWhale half of the Incubations carousel pipeline — see the
    docstring above hive_generate_incubation_tray. The only WhiteWhale-
    specific addition is selectedParticleBins (one tray-wide choice, shared
    by all 12 vials) so incubations.py can apply the bottom-3-bucket
    auto-fail rule for Standard vials (HIVE has no FACS/bucket model, so it
    never sends this)."""
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group", "WhiteWhale")
    if group != "WhiteWhale":
        return https_fn.Response(f"Unknown group for incubations: {group}", status=400)

    station_id = data.get("stationId")
    station_label = data.get("stationLabel") or station_id
    filtration_number = data.get("filtrationNumber")
    tray_index = data.get("trayIndex")
    depth_m = data.get("depthM", 0)
    x_m = data.get("xM", 0)
    y_m = data.get("yM", 0)
    vials = data.get("vials") or []
    selected_particle_bins = data.get("selectedParticleBins") or []

    if not station_id:
        return https_fn.Response("Missing stationId", status=400)
    if not vials:
        return https_fn.Response("Missing vials", status=400)

    name_stem = _whale_station_stem(station_label, station_id)
    results = []
    for vial_index, vial in enumerate(vials, start=1):
        tag, content, mimetype, suppressed = _build_incubation_vial_file(
            "White Whale", x_m, y_m, depth_m, tray_index, vial_index, vial,
            selected_particle_bins=selected_particle_bins
        )
        if suppressed:
            continue  # IncubationsAdmin recorded "failed" for this vial — no file at all
        ext = "csv" if mimetype == "text/csv" else "txt"
        filename = f"{name_stem}_Filtration{filtration_number}_Incubation_{tag}.{ext}"
        try:
            file_id = upload_to_drive_with_retries(
                GROUP_DRIVE_FOLDERS["WhiteWhale"], filename, content, mimetype=mimetype
            )
            results.append({"filename": filename, "driveFileId": file_id})
        except Exception as err:  # noqa: BLE001 - log and continue, same pattern as whale_generate_lcms_spectra
            print(f"Incubation vial upload failed for {filename}: {err}")
            results.append({"filename": filename, "failed": True})

    return https_fn.Response(
        json.dumps({"status": "ok", "vials": results}),
        status=200,
        content_type="application/json",
    )


# ======================================================================
# Orbiter View — plume fly-by data. The client reads the .dat file from the
# site's assets/ folder and posts its contents here; this uploads it as-is
# (same name, no version suffix) to the requesting team's Drive folder.
# ======================================================================

@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def orbiter_upload_plume_data(req: https_fn.Request) -> https_fn.Response:
    data = req.get_json(silent=True)
    if not data:
        return https_fn.Response("Missing JSON body", status=400)

    group = data.get("group")
    flyby = data.get("flyby")
    content = data.get("content")

    if group not in GROUP_DRIVE_FOLDERS:
        return https_fn.Response(f"Unknown group: {group}", status=400)
    if flyby not in (1, 2):
        return https_fn.Response("flyby must be 1 or 2", status=400)
    if not isinstance(content, str) or not content:
        return https_fn.Response("Missing plume data content", status=400)

    filename = f"PlumeFlyby{flyby}.dat"
    file_id = upload_to_drive(GROUP_DRIVE_FOLDERS[group], filename, content, mimetype="text/plain")

    return https_fn.Response(
        json.dumps({"status": "ok", "filename": filename, "driveFileId": file_id}),
        status=200,
        content_type="application/json",
    )


# ... (existing imports and code stay above this) ...

DRONE_COUNT = 50  # keep in sync with js/games/hive-drone-explorer/config.js
STATION_COUNT = 4  # keep in sync with js/games/whitewhale-tether/config.js

def delete_collection(collection_ref, batch_size=100):
    """Firestore has no single 'delete collection' call — must delete
    documents in batches until none remain."""
    docs = collection_ref.limit(batch_size).stream()
    deleted = 0
    for doc in docs:
        doc.reference.delete()
        deleted += 1
    if deleted >= batch_size:
        # more may remain — recurse
        delete_collection(collection_ref, batch_size)


def _initial_incubation_tray():
    """One carousel slot — 'unused' until a participant configures and
    submits all incubations.VIALS_PER_TRAY vials; 'complete' once
    IncubationsAdmin has recorded every vial's outcome AND the lock timer
    has elapsed AND the files have uploaded. One-time use: a tray never
    returns to 'unused' once it leaves that state (see each engine's own
    submitTray()/resolveTray())."""
    return {
        "status": "unused",
        "vials": [None] * incubations.VIALS_PER_TRAY,
        "selectedParticleBins": [],  # WhiteWhale only — [] is a no-op for HIVE
        "fundingDroneId": None,      # HIVE only — null is a no-op for WhiteWhale
        "submittedAt": None,
        "lockEndsAt": None,
        "timerElapsed": False,
        "adminResolvedAt": None,
        "filesGenerated": False,
        "results": None,
    }


def _initial_incubation_carousel():
    """Must match initialIncubationCarousel() in both
    hive-drone-explorer/base-station-engine.js and
    whitewhale-tether/tether-engine.js."""
    return {"trays": [_initial_incubation_tray() for _ in range(incubations.TRAYS_PER_CAROUSEL)]}


def _initial_base_station_state():
    """Must match initialBaseStationState() in
    js/games/hive-drone-explorer/base-station-engine.js."""
    return {
        "selectedDroneId": None,
        "volumeToAnalyzeL": None,
        "instrument": None,
        "stationStatus": "standby",
        "currentRun": None,
        "statusLog": [],
        "incubationCarousel": _initial_incubation_carousel(),
        "lastUpdated": firestore.SERVER_TIMESTAMP,
    }


def _reset_hive(group_ref, group):
    """HIVE drone-explorer reset: wipe box-visit + analysis-sample counters,
    every drone, and the base station."""
    delete_collection(group_ref.collection("boxVisits"))
    delete_collection(group_ref.collection("analysisSamples"))

    drones_ref = group_ref.collection("drones")
    for i in range(1, DRONE_COUNT + 1):
        drone_id = f"{group}-{i:02d}"
        drones_ref.document(drone_id).set({
            "status": "awaiting_command",
            "position": {"x": 0, "y": 0, "z": 0},
            "commandQueue": [],
            "hazardWarning": None,
            "destructionPoint": None,
            "destruction": None,
            "sample": None,
            "lastUpdated": firestore.SERVER_TIMESTAMP
        })

    group_ref.collection("baseStation").document("state").set(_initial_base_station_state())

    return {"dronesReset": DRONE_COUNT}


def _initial_tether_stations():
    """Must match initialStations() in js/games/whitewhale-tether/tether-engine.js."""
    return [
        {
            "id": f"station-{i}",
            "label": f"Station {i}",
            "assignedDepthM": None,
            "status": "awaiting_depth_assignment",
            "travelStartedAt": None,
            "arrivalAt": None,
            "deployingEndsAt": None,
            "collectingEndsAt": None,
            "lastCollection": None,
            "cytometer": {"status": "operational", "totalVolumeFilteredL": 0},
            "incubationCarousel": _initial_incubation_carousel(),
        }
        for i in range(1, STATION_COUNT + 1)
    ]


def _initial_whale_advanced_state():
    """Must match initialAdvancedState() in
    js/games/whitewhale-tether/advanced-station-engine.js."""
    return {
        "lockedStationId": None,
        "phase": "idle",
        "requestedVolumeL": None,
        "currentFiltrationNumber": None,
        "facsBinTotals": None,
        "facsCellTotals": None,
        "facsVesicleTotals": None,
        "incubationVolumeUsedL": 0,
        "sizeBinsUsed": [],
        "selectedSizeBins": [],
        "selectedInstrument": None,
        "selectedWorkup": None,
        "currentRun": None,
        "statusLog": [],
        "lastUpdated": firestore.SERVER_TIMESTAMP,
    }


def _reset_whitewhale(group_ref):
    """WhiteWhale tether reset: wipe sample/filtration counters, the tether
    state doc (incl. every station's flow cytometer), the advanced-data
    session, any pending LCMS Spectra roulette request, and the LCMS Spectra
    no-repeat usage tracking (a fresh session restarts every pool's "already
    used" list too). Does NOT touch drones — WhiteWhale has none."""
    delete_collection(group_ref.collection("stationSamples"))
    delete_collection(group_ref.collection("filtrationSamples"))
    group_ref.collection("lcmsSpectraRequest").document("state").delete()
    group_ref.collection("lcmsSpectraUsage").document("state").delete()

    group_ref.collection("tether").document("state").set({
        "scanStartedAt": None,
        "tetherX": None,
        "tetherY": None,
        "tetherLocationConfirmedAt": None,
        "tetherStatus": "not_deployed",
        "tetherDeployStartedAt": None,
        "tetherDeployedAt": None,
        "oceanDepthM": None,
        "depthsLocked": False,
        "depthsSetAt": None,
        "stations": _initial_tether_stations(),
        "lastUpdated": firestore.SERVER_TIMESTAMP,
    })
    group_ref.collection("advancedStation").document("state").set(_initial_whale_advanced_state())

    return {"stationsReset": STATION_COUNT}


@https_fn.on_request(cors=options.CorsOptions(cors_origins="*", cors_methods=["POST"]))
def reset_group(req: https_fn.Request) -> https_fn.Response:
    data = req.get_json(silent=True)
    if not data or "group" not in data:
        return https_fn.Response("Missing 'group' in request body", status=400)

    group = data["group"]
    if group not in GROUP_DRIVE_FOLDERS:
        return https_fn.Response(f"Unknown group: {group}", status=400)

    db = firestore.client()
    group_ref = db.collection("groups").document(group)

    # Each group's first game has its own reset needs. "Reset WhiteWhale"
    # touches only the tether game; "Reset HIVE" touches only the drone game.
    if group == "WhiteWhale":
        result = _reset_whitewhale(group_ref)
    else:
        result = _reset_hive(group_ref, group)

    # Shared by both teams: clear the orbiter timeline (the admin re-unlocking
    # the Orbiter View restarts it) and re-lock every page for this group.
    group_ref.collection("orbiter").document("state").delete()
    db.collection("missionState").document("unlocks").set({f"{group}_unlocked": []}, merge=True)

    return https_fn.Response(
        json.dumps({"status": "ok", "group": group, **result}),
        status=200,
        content_type="application/json"
    )
