# Architecture

stellarlib gives unified, provenance-first access to theoretical stellar
spectral libraries — model-atmosphere flux grids published on
(Teff, log g, [M/H], ...) parameter nodes. The design follows the
companion package `stellariso` (isochrones): native fidelity first, a
traceable unified layer above it, provenance on every object, data
acquired in the form the source publishes, and no silent fallbacks. The
places where a spectral library is not an isochrone table are called out
below.

## The two layers

```mermaid
flowchart TB
    FILES["published files<br/>BOSZ resam (flux, continuum; no wavelength column)<br/>+ per-resolution wave sidecar<br/>TLUSTY vis (wavelength, H)"]
    subgraph NATIVE["native layer (verbatim)"]
        NS["NativeSpectrum<br/>arrays exactly as parsed<br/>wavelength may be None (resam)<br/>continuum may be None (vis)<br/>no clipping, no unit conversion"]
    end
    subgraph UNIFIED["unified layer (traceable)"]
        UV["UnifiedView<br/>wavelength / wavelength_um /<br/>eddington_flux / surface_flux / continuum<br/>fixed transformation vocabulary"]
    end
    SP["Spectrum base<br/>NodeSpectrum (one published node)<br/>InterpSpectrum (one query's answer<br/>+ record, corner nodes, weights)<br/>+ SpectrumSet (lightweight node index<br/>+ lazy loader)"]
    GRID["SpectrumGrid (queries live here)<br/>UnifiedSpectra: family facade<br/>axes tell the truth; holes reported<br/>node() strict / spectrum() interpolating<br/>multilinear / voronoi"]
    DB["database<br/>blueprint + two-state scan<br/>whole-package mirroring<br/>register_local_product"]
    MAT["materialize<br/>merged (axes, wavelength) block<br/>sources sidecar + verification"]
    FILES -->|"reader"| NS --> SP --> GRID
    NS --> UV
    GRID --> MAT
    DB --> GRID
```

**Native layer.** One `NativeSpectrum` per published file: the numeric
arrays exactly as parsed, the verbatim header lines, and the metadata the
filename or header states. Where the format omits a column the attribute
is `None` — BOSZ resam files carry no wavelength (the sidecar grid is a
separate file and a separate, explicit pairing decision); TLUSTY files
carry no continuum. Nothing is renamed, converted, clipped, or filled.

**Unified layer.** A lazy view mapping the native arrays onto a fixed
field vocabulary (`wavelength`, `wavelength_um`, `eddington_flux`,
`surface_flux`, `continuum`) through per-family field specs declared in
the registry. Transformations come from a closed vocabulary — `4 pi * x`,
`x * 1e-4`, `10 ** x` — never free-form code. The air/vacuum wavelength
convention is the product's own and is never converted.

### Where this deliberately differs from stellariso

1. **Cross-node interpolation is a core feature, not a refused
   operation.** stellariso refuses interpolating between isochrones
   because no trusted alignment coordinate exists; a spectral library's
   (Teff, log g, [M/H]) axes exist precisely to be interpolated. Every
   interpolation is therefore audited instead of forbidden: the
   `InterpolationRecord` on `last_record` carries the method, the exact
   corner nodes and their parameter values, the weights, and the clamp
   state.
2. **Lazy node index + materialized side-products.** An isochrone
   product is one file; a spectral library is hundreds to thousands of
   gzip files. A `SpectrumSet` is a lightweight index (coordinates,
   paths, filename facts); spectra materialize on demand and cache on
   the grid. The inverse operation is explicit: `materialize_grid`
   merges a complete-rectangle grid into the array block sparse-matrix
   consumers want, with a sidecar recording every source checksum — the
   block is a derived artifact, the source files remain the truth.

## Grids, holes, and interpolation policy

`grid.axes` reports the values that actually exist — never a declared
rectangle. `grid.holes` lists the cells of the axis-product that have no
published node (about 8.5% of MARCS models are unpublished, mostly at
low log g); holes are reported, never silently filled.

Selection and interpolation are separate decisions, and the result
type states which one you made: `node(...)` answers a `NodeSpectrum`
(published node, strictly — off-node coordinates raise), `spectrum(...)`
always answers an `InterpSpectrum` carrying its record, and the legacy
selection entry points answer the node annotated with selection info.

- **Selection** (`get_spectrum(method=...)`): `exact` fails loudly;
  `nearest` snaps with a warning and a record — as in stellariso.
- **Point queries** (`spectrum(interp=..., range_policy=...)`):
  - an exact node hit returns the published spectrum's data unchanged
    (`method="exact-node"`, weight 1.0 on the node — no interpolation
    happens at all, but the answer is still an `InterpSpectrum`, so the
    type alone never claims "published node" for a query result);
  - `interp="multilinear"` (default) interpolates linearly in every
    axis over the bracket cell's 2^N corners — linear in Teff, log g,
    [M/H], matching the libraries' own axis labeling. A holed bracket
    cell raises `GridHoleError`;
  - `interp="voronoi"` answers with the single nearest published node
    (distances step-normalized per axis, so a 250 K Teff step and a
    0.25 dex log g step are comparable). This is the hole-tolerant
    path: it never invents data between nodes, and says so — a
    `VoronoiInterpolationWarning` fires and the record names the node;
  - `range_policy="strict"` refuses out-of-range coordinates (no
    extrapolation); `"clamp"` clamps to the edge cell with a warning
    and a record. The clamped-light fraction of a population is an
    application-level quantity, not the library's.
- **The raw corner mechanism** (`corner_weights` / `corner_spectrum`)
  exposes the rectangular machinery itself: corner order is C order over
  the axes in declaration order (for (teff, log g, [M/H]):
  `c = 4*dt + 2*dg + d*m`; for (teff, log g): `c = 2*dt + d*g`), flat
  indices ravel the axis product, degenerate single-value axes are
  legal (Teff ladders). This is the contract the downstream
  sparse-matrix consumers (and `materialize`) pair with.
- **Wavelength resampling** (`resample_wavelengths`) is linear in
  wavelength, refuses extrapolation, and records itself in provenance —
  the result is a derived product and never masquerades as native.
- The no-transform principle bounds the native layer, not the unified one: what a mirror holds is verbatim, and the transformations the unified structure needs for interpolation are legitimate derived operations — provenance-recorded, never replacing the native data. This is the clause the planned rorig read side rests on: those spectra publish at per-file native samplings with no shared grid, so cross-node interpolation requires an explicit resampling onto a shared wavelength grid, carried out and recorded like every other resample.

Flux interpolation runs in the linear space the libraries publish
(including the upstream-clipped exact-zero rows); quirks are recorded in
the registry notes, never patched in code.

### Empirical libraries: the scatter paradigm (MILES, STELIB)

An empirical library is not a model grid: its stars are observed points
scattered through (Teff, log g, [M/H]) — 985 of them at MILES (946
carrying complete parameters), 255 at STELIB (207 complete) — and each
spectrum's flux is what the library published: relative at MILES
(arbitrary per-star normalization), absolute spectrophotometry at
STELIB (`observed_flux_density`, erg/(s cm² Å)). Both facts change the query
contract, not the container: the product is still one whole official
package (the FITS tarball + the parameter table + the page snapshot),
still mirrored verbatim, still a `SpectrumSet` of lazy `GridNode`s —
the coordinates now come from the table's row for each star (joined by
the s-number), and `axes`/`holes` describe the scatter's own value sets.

- The relative flux maps to the unified field `observed_flux` (unitless)
  and never onto `eddington_flux`/`surface_flux` — a model flux label on
  an arbitrarily-normalized observed spectrum would be a false claim.
- Interpolation between stars is refused outright: a weighted mix of two
  arbitrary normalizations is not a spectrum of anything. `voronoi`
  (nearest star) is the default and only query path, warned and recorded
  like everywhere else; `multilinear` raises.
- Stars whose table row lacks any query parameter (39 MILES stars
  report no [Fe/H]; 48 STELIB stars miss at least one of the three)
  remain held, mirrored, and verified data — they carry no query
  coordinates and are recorded by name in the set's notes, never
  silently dropped. STELIB adds two boundary cases handled the same
  honest way: a star with two corrected spectra (HD 053929) is one
  scatter point — the table's own file order picks the served file,
  the second stays held data recorded in the notes — and a table-only
  row with no spectrum files at all (LHS 235) stays in the table and
  the notes.

## The local database

```mermaid
flowchart LR
    DECL["design.json<br/>(the blueprint: full upstream library)"] --> SCAN
    subgraph CORE["database package (generic)"]
        SCAN["scan.py<br/>two-state: complete / incomplete<br/>ok | missing | nonconforming"]
        BUILD["build.py<br/>fetch missing parts<br/>never touch nonconforming"]
        INV["inventory.py<br/>database.json / README /<br/>unified-parameters.md / db_status.*"]
    end
    subgraph ADAPT["family adapters"]
        BA["bosz: directory mirrors<br/>(official bulkdl manifests<br/>+ per-file MAST fetch)"]
        TA["tlusty: whole vispec tars<br/>(20 verified archives)"]
        MA["miles / stelib: whole official<br/>packages (tarball; catalog tree)"]
        BL["basel: the author's published files<br/>(2.2 and 3.1 tarballs, format ReadMe)"]
    end
    REG["register_local_product<br/>copy or by-reference"]
    SCAN --> BUILD --> INV
    BA --> SCAN
    TA --> SCAN
    MA --> SCAN
    BL --> SCAN
    REG --> SCAN
    NET["upstream channels (HTTP)"] --> BUILD
    TR["transfer/ (export, merge, backup)<br/>adds only what is missing;<br/>invalidates the migrated portion's cache"]
    SCAN --> TR
    TR --> INV
```

The database follows the unified management architecture: a **Product**
is one directory (one whole official package + MANIFEST), a **Part** is
one file (the unit of fetching and judgment), the **Blueprint**
(design.json) is a local record of the complete upstream library — a
family declaration expands to every upstream unit, whole, and has no
partial form. A family that publishes through more than one distinct publication source
states them on its adapter (`FamilyAdapter.channels`) and its
declaration names one explicitly with no fallback between sources;
peer mirror sites of one source (such as STELIB's VizieR mirrors) are
tried in order with failed hosts demoted in-process and the actual
serving URL recorded in the manifest. The **Scanner** judges every part (`ok` /
`missing` / `nonconforming`, products `complete` / `incomplete`); the **Builder**
fetches only what is missing and never completes a product that holds
nonconforming parts (a checksum proves integrity, not design
membership). A fetch pass may run with bounded parallelism
(`build_database(fetch=FetchOptions(workers=N))`) — a speed axis only: per-part atomicity,
manifest recording, and resume semantics are identical. The **Transfer** (`database/transfer/`) moves products between
databases: `export_database` writes the plan, and `merge_database`
imports a source database — or any partial copy of one — adding only
what is missing (whole products as staged atomic copies, missing parts
into existing ones), recording conflicts for a human, and regenerating
the derived artifacts. The default no-verify merge invalidates exactly
the migrated files' signature-cache entries, so the next verify
re-hashes the migrated portion once — the scoped form of the
whole-database delete-and-reverify rule. The **Backup**
(`database/transfer/backup.py`) is the cold copy beside that live move:
a backup repository — any rsync destination, needing nothing but rsync
on its side — holds content-addressed objects
(`objects/<sha256[:2]>/<sha256>`, append-only, each file's bytes stored
once) and one complete manifest per version
(`versions/vNNNNNNN/manifest.json`: path, size, and sha256 of every
file), so any version restores from the objects it references.
`create_backup` records a version — every file hashed, through the
signature cache unless `cache=False`; tool state (`backup/`, `export/`,
`.staging`, `.restore-cache`), the root signature cache, and run logs
stay out — and keeps only the manifests under `<db>/backup/`. `push_backup` sends
just the objects the repository lacks, after checking each one against
its sha256 name (a file rewritten since its version was recorded stops
the push), and never publishes a kept version the repository cannot
restore; `verify_backup` checks presence and size or, with
`checksum=True`, content; `restore_backup` rebuilds a version into an
empty target after verifying every object against its name, needing
nothing of the database. A build run may restrict
itself to whole products with
`select=` (glob patterns over product paths) — a fetch-round concern
that never edits the blueprint. An upstream 404 is recorded as a failed fetch attempt
(status, url, time in the MANIFEST) — the part stays missing, shows in
`db_status`, and is retried on the next build; no publication claim is
inferred from an HTTP status (unpublished nodes are known only through
the confirmed family-policy constants and the holes computed from the
files actually held). Everything at the root (`database.json`, `README.md`,
`unified-parameters.md`, `db_status.*`) is regenerated from directory
contents alone, never copied between machines.

A present part with recorded evidence is verified against both recorded
quantities on every scan and build: a size mismatch is nonconforming on
its own (identical bytes cannot have different sizes), and a matching
size still pays the sha256 comparison — size equality never substitutes
for content verification. That comparison is served from the database's
**signature cache** (`signature_cache.json`, built on the
`file_quick_signature` key grammar): each file's quick signature — path
relative to the database root, plus size and mtime_ns — maps to its
sha256, so a file that did not change since its last hash is verified
with one `stat`. Fetch-time streaming hashes and registration hashes
feed the cache, so a freshly built product is never re-read. The cache
is a derived accelerator, never an authority: deleting it is always
safe and forces one full re-verify on the next scan. A scan, a
verification pass, and a backup also take `cache=False`: every file is
read and hashed in full and no cache is consulted — the in-process form
of the same full check. Keys are relative
to the root, so moving or renaming the database within one machine
keeps the cache valid; there is deliberately no cross-machine
invalidation — after migrating a database to another machine, delete
`signature_cache.json` (an mtime-preserving copy such as `cp -a` or
`tar` transfers content unverified, while a fresh `rsync` verifies by
checksum).

The **Verifier** (`verify_database`) is the explicit full-integrity
pass: it re-judges every designed product in place — recorded parts
against both recorded quantities, served from the signature cache —
and backfills evidence for present parts with no recorded sha256 (the
state a transport-failed or killed fetch pass leaves when its manifest
write was lost): the file is hashed where it lies and recorded with
`evidence: sha256_verified_in_place`, keeping any history a
half-written entry already held. It never fetches: missing parts are
reported, and nonconforming parts are left for human decision.
Backfills persist through the same chunked manifest flushes as fetch
arrivals (the cache piggybacks on those flushes too), so a pass killed
midway loses at most one chunk of evidence, and a re-run reads only
what it never reached — everything else is served from the cache.
`workers=` bounds the hashing parallelism — a speed axis only, per-part
semantics identical.

**Reporting.** Every entry point of the database layer reports through
one `log` callable — the default is `say_err` (stderr), `None` turns
the reporting off, the progress of a child rsync included: the plan of
a dry run, every NOTICE, and, through `Progress` (a clock-driven
tracker), the start, periodic beats, and end of each scan, fetch pass,
hash, verification, and merge. Results are return values, never print
output. The command-line tools under `tools/database/` are thin entry
layers over these functions and inherit the split: all reporting goes
to stderr, what a command states as its result goes to stdout, and
`--quiet` turns the reporting off (`tools/README.md`).

Each family mirrors its upstream exactly at the granularity the source
publishes (the verified facts and scales live in docs/data-sources.md):

- **BOSZ** publishes one directory per (broadening, metallicity) and an
  official bulk-download script per directory — upstream's own manifest
  of that directory's spectra (45,724 at m+0.00; the count differs by
  metallicity, 628,620 in total per broadening). A product is that whole
  directory mirror: the script is fetched first (a designed part, cached
  under its upstream name) and expanded in-build to the complete file
  list. The rorig directories additionally hold the line-identification
  product line, which the official scripts omit: each rorig mirror also
  fetches the directory's own Apache index (cached as
  `directory_index.html`) — the one complete authoritative listing that
  includes the lineid files — and enumerates them from it. The shared
  wavelength grids mirror as their own product and pair automatically
  at grid-open. The blueprint declares all 112 directories.
- **TLUSTY** publishes per-composition vispec tar archives holding both
  spectrum kinds of every atmosphere. A product is one whole tar —
  fetched once, stored verbatim, never extracted; spectra stream from
  its members. The blueprint declares all 20 archives.
- **BaSeL** publishes three files from the author's page — the 2.2
  tarball, the 3.1 tarball (holding both calibration variants), and the
  format ReadMe. Each is one whole product (`basel/2.2/library`,
  `basel/3.1/library`, `basel/format/readme`), stored verbatim and read
  directly from the archive; the calibration variant of 3.1 is a
  grid-open selection, never a fetch distinction.

Reading a mirror is a selection, never a fetch-side subset: a BOSZ
mirror interleaves every composition and vmicro variant, so opening a
grid picks one composition (`am`/`cm`, default solar-scaled) and the
family-policy vmicro per node, with the choice recorded in the set
notes. Materialization follows the grid, not any declaration:
`materialize_grid` merges the nodes of whatever grid is opened — one
product, one composition — and the mirror on disk always holds more
than any single grid over it.

Products can also enter through `register_local_product` (files you
already hold, or a hand-downloaded vispec tar) — checksummed and
recorded, copy or by-reference.

## Provenance

Every object carries a `Provenance` bundle (source records with trust
classes, data assets with checksums, transformation chains, scientific
vs software references) — the same schema as stellariso, so
cross-package tooling sees one shape. Per-file MAST URLs are recorded
for fetched BOSZ files; registered local products record their
`local_user_file` origin and checksums.
