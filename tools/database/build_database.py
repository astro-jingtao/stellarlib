"""Build (or complete) a local stellarlib database, from the CLI.

Command-line form of ``stellarlib.build_database``: every declared
family expands to its complete upstream library (whole official packages
only — directory mirrors or archive files, never subsets), and the
builder completes whatever is missing. Re-running without ``--families``
reuses the database's ``design.json``; ``--select`` restricts one round
to matching product paths without touching the blueprint. Already
verified parts are never re-fetched.

The build's reporting — the scan, every product fetched or kept, every
NOTICE, and the plan of ``--dry-run`` — goes to stderr; nothing is
written to stdout. ``--quiet`` turns the reporting off (and is refused
beside ``--dry-run``).

    python tools/database/build_database.py /path/to/database --families bosz --dry-run
    python tools/database/build_database.py /path/to/database --select "bosz/r500/m+0.00" --workers 4
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

import stellarlib
from stellarlib.database.build import FetchOptions
from stellarlib.database.scan import ADAPTERS
from stellarlib.progress import say_err


def _parse_declaration(token: str) -> dict[str, str]:
    """Parse one ``--families`` item: ``FAMILY``, or ``FAMILY=CHANNEL``
    for a family whose adapter publishes through more than one channel
    (the channel reaches the blueprint entry as ``source=``)."""
    family, has_channel, channel = token.partition("=")
    adapter = ADAPTERS.get(family)
    if adapter is None:
        raise ValueError(f"unknown family {family!r}; known: {sorted(ADAPTERS)}")
    if not has_channel:
        return {"family": family}
    if not adapter.channels:
        raise ValueError(f"family {family!r} has no selectable channel; drop '={channel}'")
    if channel not in adapter.channels:
        raise ValueError(
            f"family {family!r} takes no channel {channel!r}; known: {sorted(adapter.channels)}"
        )
    return {"family": family, "source": channel}


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: parse args, build the database, report."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("database", type=Path, help="database root (created when absent)")
    parser.add_argument(
        "--families",
        nargs="+",
        default=None,
        help="blueprint entries to declare: FAMILY (bosz, tlusty, basel, miles, stelib) or "
        "FAMILY=CHANNEL where a family has more than one publication source; "
        "omit on later runs to reuse design.json",
    )
    parser.add_argument(
        "--select",
        nargs="+",
        default=None,
        help="glob patterns over family/collection/label paths restricting this round "
        "(blueprint stays untouched)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="bounded per-pass fetch concurrency (default: 1, strictly sequential)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report the plan (missing and nonconforming parts) and touch nothing",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="bypass the quick-signature cache and read every present file",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="do not report progress and narration (errors are still printed)",
    )
    args = parser.parse_args(argv)
    if args.quiet and args.dry_run:
        print(
            "error: a dry run is all reporting, which --quiet turns off; drop --quiet",
            file=sys.stderr,
        )
        return 2

    try:
        declarations = (
            [_parse_declaration(item) for item in args.families]
            if args.families is not None
            else None
        )
        stellarlib.build_database(
            args.database,
            declarations=declarations,
            dry_run=args.dry_run,
            select=args.select,
            fetch=FetchOptions(workers=args.workers),
            cache=not args.no_cache,
            log=None if args.quiet else say_err,
        )
    except (NotADirectoryError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
