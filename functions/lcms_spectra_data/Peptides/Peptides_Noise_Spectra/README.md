# 05_peptide_matched_noise  (SIMULATED NOISE ONLY - no peptide signal)

One fake ion-trap noise spectrum per peptide spectrum in `02_formic_acid_lostcity_peptides_SIMULATED`,
matched by scan number (`scan0050_noise.csv` <-> `scan0050_mz693.8158_RT0.05.csv`).

- Peaks per file: random integer 25-50 (inclusive), all m/z distinct.
- m/z: uniform random between the matched peptide spectrum's lowest and highest recorded m/z (5 dp).
- intensity: uniform random 30-105 counts (fake ion-trap noise floor).
- Rel. Abundance = intensity / max(intensity) x 100, so the most intense peak = 100.
- Files have no `#` header block; columns are `mz,intensity,Rel. Abundance`, as in the peptide files.
- `noise_generation_key.csv`: noise file -> peptide file, peak count, m/z bounds, random seed (20261205).
- Generator: `Simulation/make_peptide_matched_noise.py` (re-running reproduces these files exactly).
