# tools/

Repository-level command-line entries. None of these ship with the
installed package — the library carries every operation below; the tools
add the command-line form.

## Top level

- `generate_parameter_docs.py` — renders `docs/unified-parameters.md`
  from the unified-parameter registry (`--check` verifies it is current).

## database/

Build, inspect, move, back up, and validate local databases — the
command-line forms of the `stellarlib.database` machinery and its
channel/physics checks:

- `build_database.py` — build or complete a database for any selection
  of families (`--families bosz tlusty basel miles stelib`; a family
  with more than one publication source is declared as `FAMILY=CHANNEL`);
  `--select` restricts one round to matching product paths;
  `--workers`, `--no-cache`, `--dry-run`, `--quiet`.
- `db_status.py` — the two-state completion report against the
  blueprint: `db_status.md` and `db_status.json` at the database root
  by default, `--stdout [md|json]` for a pipe, `--md-output PATH` /
  `--json-output PATH` for other destinations.
- `db_verify.py` — re-checks every recorded part against its size and
  sha256 and backfills missing manifest evidence; never fetches.
- `db_transfer.py` — `export`, `rsync`, `merge`, `verify`, `refresh`:
  the move/merge transport between two databases.
- `db_backup.py` — `backup`, `create`, `push`, `list`, `verify`,
  `restore`: versioned cold backups over rsync alone.
- `probe_channels.py` — reports which upstream channels this machine can
  reach, with the HTTP client the builder itself uses. Run it on any
  candidate download machine before choosing where to fetch from.
- `check_library_physics.py` — physics validation on real files
  (`BOSZ_DIR ...`): the bolometric closure, the 4 pi flux convention
  against a blackbody, and the wavelength grid's log uniformity.

Every database tool reports through one contract: progress, stage lines,
NOTICE lines, the plan of a dry run, and the progress of an rsync it runs
go to **stderr**; what a command states as its result — a summary, a
listing, findings, the path of what it wrote — goes to **stdout**, each
line flushed as it is written. `--quiet` turns the reporting off and
keeps the result and the errors; `build_database.py --quiet` is refused
beside `--dry-run`, whose whole output is the plan.
