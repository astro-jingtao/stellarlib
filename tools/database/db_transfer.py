"""Transfer and maintain a stellarlib database between machines.

Subcommands:

- ``export <db> [--name N] [--select PAT ...] [--checksums recorded|all]``
  — write a declarative selection of the database to
  ``<db>/export/<name>/`` (transfer.json, files.rsync, files.txt, and a
  receiving README). ``--checksums all`` hashes unrecorded files too.
- ``rsync <db> [--name N] --destination user@host:/path/ [--exec]`` —
  assemble the rsync transport for one export; ``--exec`` runs it.
- ``merge <source> <target> [--select PAT ...] [--verify]`` — import one
  local database (or partial copy) into another through the copy channel;
  by default invalidates migrated signature-cache entries (``--verify``
  hashes every copied part during the merge instead).
- ``verify <db> --plan <path>`` — check a database against an export
  plan (every recorded sha recomputed).
- ``refresh <db>`` — regenerate database.json, README.md,
  unified-parameters.md, and db_status.* from the product directories.

Every subcommand reports its progress and narration on stderr, the
progress of an rsync it runs included; stdout carries what it states as
its result: the assembled command, a summary, the findings, the path of
what it wrote — each line written out at once, so the two streams keep
their order when they are redirected into one. Every subcommand takes
``--quiet``: the reporting is off, stderr carries errors alone, and the
subcommand still states its result on stdout.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
import subprocess
import sys

from stellarlib.database.inventory import refresh_inventory
from stellarlib.database.transfer.export import (
    export_database,
    rsync_command,
    run_rsync,
    verify_transfer,
)
from stellarlib.database.transfer.merge import merge_database
from stellarlib.progress import say, say_err


def _log(args: argparse.Namespace) -> Callable[[str], None] | None:
    """The log a subcommand reports through: off under ``--quiet``."""
    return None if args.quiet else say_err


def _cmd_export(args: argparse.Namespace) -> int:
    try:
        result = export_database(
            args.database,
            select=args.select,
            name=args.name,
            checksums=args.checksums,
            log=_log(args),
        )
    except (FileExistsError, NotADirectoryError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    say(
        f"wrote {result.outdir / 'transfer.json'} "
        f"({result.products} products, "
        f"{result.plan['totals']['files']} files, "
        f"{result.plan['totals']['bytes']:,} bytes)"
    )
    return 0


def _cmd_rsync(args: argparse.Namespace) -> int:
    export_dir = args.database / "export" / args.name
    if not (export_dir / "files.rsync").is_file():
        print(f"error: {export_dir} carries no files.rsync — export first", file=sys.stderr)
        return 2
    say(rsync_command(args.database, export_dir, args.destination))
    if args.exec:
        try:
            run_rsync(args.database, export_dir, args.destination, log=_log(args))
        except FileNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 3
        except subprocess.CalledProcessError as exc:
            print(f"error: rsync exited with status {exc.returncode}", file=sys.stderr)
            return 2
    return 0


def _cmd_merge(args: argparse.Namespace) -> int:
    try:
        report = merge_database(
            args.source,
            args.target,
            select=args.select,
            verify=args.verify,
            log=_log(args),
        )
    except (NotADirectoryError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    say(report.summary())
    return 0 if not report.conflicts else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    try:
        report = verify_transfer(args.database, args.plan, log=_log(args))
    except (NotADirectoryError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    say(report.summary())
    for rel in report.missing:
        say(f"  missing: {rel}")
    for rel in report.size_mismatches:
        say(f"  size mismatch: {rel}")
    for rel in report.sha_mismatches:
        say(f"  sha mismatch: {rel}")
    return 0 if report.ok else 1


def _cmd_refresh(args: argparse.Namespace) -> int:
    try:
        refresh_inventory(args.database, log=_log(args))
    except NotADirectoryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: dispatch the subcommands to their handlers."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)  # an option of every subcommand
    common.add_argument(
        "--quiet",
        action="store_true",
        help="do not report progress and narration; errors and the subcommand's "
        "result are still printed",
    )

    export = sub.add_parser(
        "export", parents=[common], help="write a selection to <db>/export/<name>/"
    )
    export.add_argument("database", type=Path, help="database root")
    export.add_argument("--name", default="selection", help="export directory name")
    export.add_argument(
        "--select",
        nargs="+",
        default=None,
        help="glob patterns over family/collection/label product paths",
    )
    export.add_argument("--checksums", choices=("recorded", "all"), default="recorded")
    export.set_defaults(func=_cmd_export)

    rsync = sub.add_parser("rsync", parents=[common], help="assemble (or run) the rsync transport")
    rsync.add_argument("database", type=Path, help="database root")
    rsync.add_argument("--name", default="selection", help="export directory name")
    rsync.add_argument("--destination", required=True, help="user@host:/path/to/db/")
    rsync.add_argument("--exec", action="store_true", help="run the command")
    rsync.set_defaults(func=_cmd_rsync)

    merge = sub.add_parser("merge", parents=[common], help="import one database into another")
    merge.add_argument("source", type=Path, help="source database root")
    merge.add_argument("target", type=Path, help="target database root")
    merge.add_argument(
        "--select",
        nargs="+",
        default=None,
        help="glob patterns over family/collection/label product paths",
    )
    merge.add_argument(
        "--verify",
        action="store_true",
        help="hash every copied part against its recorded sha256 during the merge "
        "(by default migrated signature-cache entries are invalidated instead)",
    )
    merge.set_defaults(func=_cmd_merge)

    verify = sub.add_parser(
        "verify", parents=[common], help="check a database against an export plan"
    )
    verify.add_argument("database", type=Path, help="database root")
    verify.add_argument("--plan", type=Path, required=True, help="transfer.json path")
    verify.set_defaults(func=_cmd_verify)

    refresh = sub.add_parser(
        "refresh", parents=[common], help="regenerate the database-root artifacts"
    )
    refresh.add_argument("database", type=Path, help="database root")
    refresh.set_defaults(func=_cmd_refresh)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
