# Changelog

All notable changes to the stellarlib usage skill. The format follows
keep-a-changelog; one section per round, newest first.

## 2026-12-13

### Added

- Documented the BaSeL 2.2 / 3.1 semi-empirical SED libraries
  (calibration variants `WLBC99` / `PADOVA2000`, bolometric-closure
  flux convention, holes, and the 2.2 [Fe/H] mismatch quirk) in the
  model table and `references/families.md`.
- Documented the `grid.node()` (`NodeSpectrum`) / `grid.spectrum()`
  (`InterpSpectrum`) split and `spec.record`.
- Documented the database reporting contract (`log=`, default stderr,
  `log=None` silencing reporting and child rsync progress; `cache=False`
  on scans, verifications, and backups), versioned cold backups over
  rsync (`stellarlib.database.transfer.backup`), `RsyncError`, and the
  repository command-line tools under `tools/database/`.

### Fixed

- Replaced stale package-root import examples (`verify_database`,
  `export_database`, `run_rsync`, `merge_database`,
  `register_local_product`, `resample_wavelengths`,
  `materialize_grid`) with their concrete module imports and matched
  `resample_wavelengths`'s `wavelength_out` parameter name.
- Reworded the limits and empirical-family notes to state the
  library's own boundary rather than bare prohibitions.

## 2026-11-17

### Added

- Initial release, shipped inside the stellarlib package
  (`python -m stellarlib.skills` prints the skills root): a
  user-facing usage skill covering the library inventory and model
  strings, spectrum queries (exact / multilinear / voronoi nearest,
  MILES nearest-star-only), grid opening from files or a database,
  database building (`dry_run` first, `select=` rounds, `workers=`),
  integrity verification (`verify_database`, the signature cache and
  its migration rule), registration of held files, resampling, and the
  corner/materialize bulk access — plus a per-family reference
  (coverage, flux conventions, pitfalls) and an error-meaning table.
