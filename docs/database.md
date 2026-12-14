# The local database

How stellarlib builds, verifies, moves, and backs up a local
database of whole upstream packages: the product/part/blueprint
model, the two-state scanner, the builder, the signature cache,
transfer, and cold backups. The data model this sits in — native
and unified layers, grids, interpolation — is in
`architecture.md`; the verified upstream facts per family are in
`data-sources.md`.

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
