"""Verify a stellarlib database in place and backfill missing manifest evidence.

Command-line form of ``stellarlib.database.build.verify_database``:
re-checks every recorded part against both size and sha256 (served from
the quick-signature cache unless ``--no-cache`` is given), backfills
evidence for present files whose manifest write was lost, and never
fetches anything.

Progress and per-product lines go to stderr; stdout carries the summary
line and any nonconforming part findings. ``--quiet`` turns the stderr
reporting off while keeping the summary, findings, and errors. Exits 1
when any nonconforming part is found, 2 on usage or blueprint errors,
and 0 otherwise.

    python tools/database/db_verify.py /path/to/database --workers 8
    python tools/database/db_verify.py /path/to/database --select "bosz/r500/*" --no-cache
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from stellarlib.database.build import verify_database
from stellarlib.progress import say, say_err


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: verify recorded parts in place and print the summary."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("database", type=Path, help="database root")
    parser.add_argument(
        "--select",
        nargs="+",
        default=None,
        help="glob patterns over family/collection/label paths restricting this pass",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="bounded hashing concurrency (default: 1, strictly sequential)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="bypass the database's quick-signature cache: every file is read and hashed",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="do not report progress and per-product lines; the summary, findings, "
        "and errors are still printed",
    )
    args = parser.parse_args(argv)

    try:
        report = verify_database(
            args.database,
            select=args.select,
            workers=args.workers,
            cache=not args.no_cache,
            log=None if args.quiet else say_err,
        )
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    recorded_ok = sum(v.recorded_ok for v in report.products)
    backfilled = sum(v.backfilled for v in report.products)
    missing = sum(v.missing for v in report.products)
    nonconforming = [
        (v.label_path, part, reason) for v in report.products for part, reason in v.nonconforming
    ]
    status = "FAILED" if nonconforming else "OK"
    say(
        f"verify {report.root}: {status} — {len(report.products)} product(s), "
        f"{recorded_ok} verified, {backfilled} backfilled, "
        f"{missing} missing, {len(nonconforming)} nonconforming"
    )
    for product, part, reason in nonconforming:
        say(f"  nonconforming: {product}/{part}: {reason}")
    return 1 if nonconforming else 0


if __name__ == "__main__":
    raise SystemExit(main())
