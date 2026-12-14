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

The database layer — the product/part/blueprint model, the two-state
scanner and builder, the signature cache, transfer, and cold backups —
has its own document: `docs/database.md`. Its command-line forms are
listed in `tools/README.md`.

## Provenance

Every object carries a `Provenance` bundle (source records with trust
classes, data assets with checksums, transformation chains, scientific
vs software references) — the same schema as stellariso, so
cross-package tooling sees one shape. Per-file MAST URLs are recorded
for fetched BOSZ files; registered local products record their
`local_user_file` origin and checksums.
