# CLAUDE.md — stellarlib

Agent guide for this repository. Human-facing documentation lives in the
README and the `docs/` tree; consult them before editing:

@README.md

## Project facts

- Science library: unified, provenance-first access to theoretical stellar
  spectral libraries (BOSZ 2024 first, TLUSTY second). See
  `docs/architecture.md` for the two-layer (native/unified) data model.
- All git-tracked content (code, comments, docs, commit messages) is written
  in English.
- Tests: `pytest` from the repo root; network-dependent tests are marked
  `network` and excluded from the default run via `-m "not network"` in CI
  (run them explicitly when needed).
- Test fixtures under `tests/data/` are trimmed excerpts of real upstream
  files (or documented format-equivalent synthetic files); each carries a
  `README.md` describing its derivation. Never hand-edit fixture data.

## Conventions

- Runtime dependencies stay minimal: numpy, astropy, scipy, requests.
- Prefer mature library implementations (numpy/astropy/scipy) over hand-rolled
  algorithms; self-written numerics are a defect, not a feature.
- No silent fallbacks: errors surface (fail clearly), and any data
  transformation must be recorded in provenance objects.
- Upstream channels vs. mirrors: different publication sources (for
  example, an author's website vs. VizieR) use explicit channel
  selection and never silently fall back between sources; different
  mirror sites of the same publication source (for example, VizieR
  mirror hosts) use an ordered peer list — try hosts in order, demote
  failed hosts in-process, record the actual serving URL, and emit no
  fallback warning.
- No downstream-specific content in tracked files: stellarlib does not
  target any specific downstream service. Even when development is
  driven by or synced with downstream tasks, downstream-specific
  content (capability mapping tables, workorder coordination,
  consumer-specific parity notes) must never appear in git-tracked
  files; keep it local in `CLAUDE.local.md` or `.claude/private/`.
- No data clipping or zeroing: native spectra are preserved verbatim; quirks
  of the published files are recorded in notes, never "fixed" in code.
- The no-transform principle bounds the native layer: transformations the unified layer needs for interpolation (wavelength resampling; aligning the rorig native-sampling spectra onto a shared grid) are permitted as explicit, provenance-recorded derived operations that never rewrite or replace the native files.
- `__init__` files export no convenience piles: `stellarlib/__init__.py`
  holds only the whole-library entry verbs (`open_grid`, `construct`,
  `open_database`, `build_database`) plus `__version__` (5 importables,
  hard cap); subpackage `__init__` files hold docstrings, and
  implementation modules (`models/`, `registry/`) hold their own code.
  Everything else is imported from its concrete module — tests, docs,
  and downstream code all use deep absolute paths.
- Invoking an autonomous run is itself the user's explicit commit
  authorization.
- The package ships a Claude Agent Skill documenting its usage
  (`src/stellarlib/skills/`, installed as package data and discoverable
  via `python -m stellarlib.skills`; never deployed by the installation
  itself). When the public API changes, update the skill in the same
  change so the shipped documentation stays true.
- Docstrings use numpydoc sections with typed parameter entries:
  `name : type`, and `name : type, optional` when the parameter has a
  default (its value is left to the signature). The type is the
  parameter's annotation in words — builtins and `callable` in lower
  case, a class by its name (`pathlib.Path`, `SignatureCache`),
  alternatives joined with `or`, a container spelled out (`list of str`,
  `mapping of str to Any`) and delimited so that `or` stays an
  alternative (`(list of str) or None`, `iterable of (str or pathlib.Path)`).
  A `Parameters` section names every parameter of the function; a class's
  section documents its constructor's parameters; `*args`/`**kwargs`
  entries carry no type. `tests/test_docstring_params.py` verifies every
  `Parameters` section against its annotations.
