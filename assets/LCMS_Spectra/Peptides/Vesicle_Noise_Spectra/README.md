# 06_vesicle_abiotic_matched_noise  (SIMULATED NOISE ONLY - no vesicle/abiotic signal)

One fake ion-trap noise spectrum per spectrum in `04_vesicle_abiotic_signal_SIMULATED`,
matched by scan number (`scan0060_noise.csv` <-> `scan0060_mz217.1547_RT0.06.csv`).

- Peaks per file: random integer 25-50 (inclusive), all m/z distinct.
- m/z: uniform random between the matched vesicle spectrum's lowest and highest recorded m/z (5 dp).
- intensity: uniform random 30-105 counts (fake ion-trap noise floor).
- Rel. Abundance = intensity / max(intensity) x 100, so the most intense peak = 100.
- Files have no `#` header block; columns are `mz,intensity,Rel. Abundance`.
- `noise_generation_key.csv`: noise file -> vesicle file, peak count, m/z bounds, random seed (20261206).
- Generator: `Simulation/make_vesicle_matched_noise.py` (re-running reproduces these files exactly).
