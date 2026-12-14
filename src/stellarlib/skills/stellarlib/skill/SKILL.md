---
name: stellarlib
description: Use the installed stellarlib Python package to read, mirror, verify, move, back up, and query published stellar spectral libraries — BOSZ 2024 and TLUSTY OSTAR2002/BSTAR2006 model grids, the semi-empirical BaSeL 2.2/3.1 SED libraries, plus the MILES and STELIB empirical libraries. Use when a task names stellarlib or asks to build, verify, transfer, or back up a stellar-spectra database (build_database, verify_database, register_local_product, export_database, merge_database, create_backup, push_backup, restore_backup, or the tools under tools/database), to open a grid (open_grid, construct, db.grid), to query a spectrum (grid.node, grid.spectrum — multilinear or voronoi nearest node; MILES/STELIB nearest star), to read unified fields (surface_flux, eddington_flux, observed_flux, observed_flux_density), to resample wavelengths, to materialize a grid, to silence or redirect its progress reporting (log=None) — or when an error such as GridHoleError, UnsafeInterpolationError, WavelengthGridError, or RsyncError appears in stellarlib output.
---

# stellarlib usage

## Role

You operate the installed stellarlib package: read published stellar
spectral libraries faithfully, mirror them into a local database,
verify integrity, move and back that database up, and query spectra at
physical parameters. stellarlib is read-side tooling — it fetches only
what a build is told to mirror, and never transforms the published
data.

## The libraries and their model strings

| model string | kind | flux you read | queries |
| --- | --- | --- | --- |
| `bosz/2024` | model grid (8 broadenings × 14 metallicities) | `surface_flux` (F_λ = 4πH_λ) or `eddington_flux` | multilinear (default), voronoi on holed cells |
| `tlusty/OSTAR2002`, `tlusty/BSTAR2006` | model grid (per-composition tars) | `surface_flux` or `eddington_flux` | multilinear (default), voronoi |
| `basel/2.2`, `basel/3.1` | semi-empirical SED library (one file per metallicity) | `surface_flux` or `eddington_flux` | multilinear (default); node sets differ per metallicity, so holes are common and `voronoi` is often the right query |
| `miles/2011` | empirical library (985 observed stars) | `observed_flux` (relative, unitless) | nearest star only |
| `stelib/2003` | empirical library (255 observed stars, VizieR III/232) | `observed_flux_density` (erg/(s cm² Å), absolute) | nearest star only |

A BaSeL 3.1 grid serves one of two published calibrations, stated when
it is opened: `variant="WLBC99"` (matches empirical colour–temperature
relations) or `variant="PADOVA2000"` (globular-cluster CMDs with Padova
2000 isochrones). There is no default — the choice is scientific.
BaSeL 2.2 takes no variant.

Read `references/families.md` for each family's coverage, flux
convention, and pitfalls — before answering any question about what a
number means or which family fits a temperature range.

## Reporting (`log`)

Every database function takes `log=` — a callable receiving one line
per report: the plan of a dry run, NOTICE lines, and the start,
periodic progress, and end of each scan, fetch, hash, verification,
merge, or backup. The default prints to stderr; `log=None` silences it,
the progress of a child rsync included. Results are return values,
never print output.

## Common tasks

### Query one spectrum

```python
import stellarlib

grid = stellarlib.open_grid("path/to/files", model="bosz/2024")
node = grid.node(teff=4000.0, log_surface_gravity=3.0, m_h=0.0)   # a published node, strictly
spec = grid.spectrum(teff=4125.0, log_surface_gravity=3.1, m_h=-0.3)
flux = spec.unified["surface_flux"]          # F_λ = 4πH_λ

miles = stellarlib.construct("miles/2011", database="my-db")
star = miles.spectrum(teff=4125.0, log_surface_gravity=1.4, m_h=-0.3)
flux = star.unified["observed_flux"]         # relative, per-star normalization
```

- `grid.node(...)` answers the published node's spectrum (a
  `NodeSpectrum`): a coordinate between node values raises
  `GridPointNotFoundError`, an unpublished node `GridHoleError`.
- `grid.spectrum(...)` always answers an `InterpSpectrum` carrying
  `spec.record` (also left on `grid.last_record`): the method, the
  exact corner nodes, their weights, and the clamp state. An exact node
  hit returns the node's data unchanged (`record.method ==
  "exact-node"`, weight 1.0 on that node).
- `interp="voronoi"` returns the nearest node/star — a warning fires and
  the record names the node; this is the hole-tolerant path for
  BOSZ/TLUSTY/BaSeL and the ONLY path for the empirical libraries MILES
  and STELIB (multilinear is refused there: mixing two observed stars
  is not an observation of anything, and STELIB stars sit on per-star
  wavelength grids).
- `range_policy="strict"` (default) refuses out-of-range coordinates;
  `"clamp"` clamps with a warning.

### Open a grid from files or a database

```python
grid = stellarlib.open_grid("path/to/files", model="bosz/2024")
db = stellarlib.open_database("my-db")
grid = db.grid("bosz/2024", collection="r500", label="m+0.00")
basel = db.grid("basel/3.1", variant="WLBC99")
```

`grid.axes` lists the values that exist; `grid.holes` the missing cells
of the axis product. A BOSZ mirror needs its composition selection
(`am`/`cm` default solar-scaled, `vmicro` the family policy) and pins
its wavelength sidecar automatically from the database.

### Build (mirror) a database

```python
stellarlib.build_database("my-db", dry_run=True,
    declarations=[dict(family="bosz"), dict(family="tlusty"),
                  dict(family="basel"),
                  dict(family="stelib", source="adac")])
```

Always `dry_run` first. The blueprint declares the family's COMPLETE
upstream surface; a plain run without `select=` starts mirroring
everything declared (BOSZ alone is ~13 TB — pass `select=` glob
patterns to fetch whole products one round at a time). `fetch=FetchOptions(workers=N)`
parallelizes one fetch pass; per-part semantics are identical. A family
with more than one fetch channel takes `source=` in its declaration
(STELIB: `"cds"`, the canonical default, or `"adac"`, the verified
mirror; no fallback between channels).

### Verify integrity

```python
from stellarlib.database.build import verify_database
verify_database("my-db", workers=8)      # cache=False reads every file in full
```

Re-checks every recorded part against size + sha256, backfills records
for present files whose manifest write was lost, learns
`signature_cache.json` (unchanged files then cost one stat), and never
fetches. After migrating a database to another machine, invalidate the
migrated portion (the merge below does this) or delete
`signature_cache.json` for a whole-database move, then verify once
(mtime-preserving copies do not verify content in transit).

### Move a database between machines (export → transport → merge)

```python
from stellarlib.database.transfer.export import export_database, run_rsync, verify_transfer
from stellarlib.database.transfer.merge import merge_database
export_database("db-a", select=["stelib/library/all"])   # plan under db-a/export/selection/
run_rsync("db-a", "db-a/export/selection", "host:/path/db-b/")   # or any byte copy
r = merge_database("db-b-landed-copy", "db-b")           # adds what is missing
print(r.summary())                                        # merged / completed / kept / conflicts
```

- Any subset of product directories is itself a legal database for the
  merge; conflicts (both sides hold a part, shas disagree) are
  recorded, never resolved.
- Default no-verify merge: fast copy; exactly the migrated files'
  cache entries are invalidated, so `verify_database` re-hashes the
  migrated portion once — run it to establish local evidence.
- `merge_database(..., verify=True)`: hashes every copied part against
  the source's recorded sha256 during the merge (a mismatch aborts
  loudly) and seeds the cache with the verified answers.
- `verify_transfer(db, plan)` checks a landed copy against its
  transfer.json before merging.

### Back up and restore (cold backups over rsync)

```python
from stellarlib.database.transfer.backup import (
    create_backup, list_backups, push_backup, restore_backup, verify_backup)

version = create_backup("my-db")       # a version under my-db/backup/; cache=False reads every file
push_backup("my-db", "user@host:/path/backups/stellarlib/")   # only the objects it lacks
verify_backup("my-db", "user@host:/path/backups/stellarlib/", checksum=True)
list_backups("my-db", "user@host:/path/backups/stellarlib/")
restore_backup("user@host:/path/backups/stellarlib/", "restored-db")
```

- A repository is any rsync destination (a local path,
  `user@host:/path/`, an rsync module; the directory must exist). It
  holds content-addressed objects and one complete manifest per
  version, so any pushed version restores after the loss of the whole
  database; the remote side needs nothing but rsync.
- A push refuses a version whose file changed since it was recorded
  (`DataIntegrityError`) and never publishes a version the repository
  cannot restore.
- `restore_backup` needs nothing of the database: it pulls a version's
  objects, verifies each against its sha256 name, and rebuilds the
  tree into an empty directory.

### Command-line tools (a repository checkout)

Every operation above has a command-line form under `tools/database/`:
`build_database.py`, `db_status.py`, `db_verify.py`, `db_transfer.py`
(`export`, `rsync`, `merge`, `verify`, `refresh`), `db_backup.py`
(`backup`, `create`, `push`, `list`, `verify`, `restore`). Reporting
goes to stderr, the command's result to stdout; `--quiet` silences the
reporting.

```
python tools/database/build_database.py my-db --families bosz tlusty --dry-run
python tools/database/db_status.py my-db --stdout json --no-cache
python tools/database/db_transfer.py merge db-a db-b
python tools/database/db_backup.py backup my-db --destination user@host:/path/backups/stellarlib/
```

### Register files you already hold

```python
from stellarlib.database.build import register_local_product
register_local_product("my-db", "tlusty", "ostar_g",
    files=vis_files, note="extracted vispec tar")
```

### Resample and bulk access

```python
from stellarlib.grids.interp import resample_wavelengths
from stellarlib.materialize import materialize_grid
spec2 = resample_wavelengths(spec, wavelength_out=new_grid)   # recorded, never native
idx, w, clamped = grid.corner_weights(teff=4125.0, log_surface_gravity=3.1, m_h=-0.3)
rows = grid.corner_spectrum(idx[0])          # (2^N, n_wave)
materialize_grid(grid, "block")              # block.npz + block.sources.json
```

## Reading a result

- `spec.unified[field]` — arrays through the registry's field specs;
  `spec.field_info(field)` states the mapping.
- `spec.native` — the verbatim file arrays; nothing is clipped, zeroed,
  or renamed.
- `spec.provenance` — assets, source records, references on every
  object.
- `grid.last_record` — the InterpolationRecord of the last point query
  (method, nodes, weights, clamping).

## Errors and what they mean

| error | meaning | usual next step |
| --- | --- | --- |
| `GridHoleError` | the bracket cell misses a published node | `interp="voronoi"`, or pick a hole-free collection |
| `UnsafeInterpolationError` | query outside the axis ranges | `range_policy="clamp"` if clamping is acceptable |
| `WavelengthGridError` | a BOSZ product has no wavelength sidecar paired | pass `wave_path=`, or mirror the `wavelength_grids` product |
| `GridPointNotFoundError` | no node at the coordinates (and not a hole) | `grid.spectrum(...)` to interpolate, or check `grid.axes` for what exists |
| `DataIntegrityError` | a file fails its recorded evidence, or changed since its backup version was recorded | `verify_database` to localize; never re-fetch over it silently |
| `RsyncError` | an rsync run stellarlib started failed (transfer, backup) | read rsync's own message beside it; check the destination path and that rsync is on PATH |

## Out of Scope / Limits

- Stellar evolution tracks and isochrones are outside stellarlib (the
  companion package `stellariso` covers them).
- stellarlib does not provide SED weighting, dust extinction,
  photometry, or population synthesis; applications build those on top
  of stellarlib's primitives.
- stellarlib refuses cross-star interpolation on the empirical
  libraries (`multilinear` raises) and does not map MILES relative
  flux onto physical model-flux fields.

## Supporting Files

- `references/families.md` — per-family coverage, formats, flux
  conventions, and pitfalls. Read before interpreting any family's
  numbers or choosing a family for a parameter range.
