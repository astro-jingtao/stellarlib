"""Versioned cold backups of a stellarlib database over rsync alone.

A backup repository (any rsync destination: a local path, user@host:/path/,
an rsync module; the directory must exist) holds content-addressed objects
(``objects/<sha256[:2]>/<sha256>``, append-only, each file's bytes stored
once) and one complete manifest per backup (``versions/vNNNNNNN/manifest.json``:
path, size and sha256 of every file). Any version restores from the objects
it references; the remote side needs nothing but rsync. The sending side keeps
only the manifests under ``<db>/backup/``.

Subcommands:

- ``backup <db> [--destination user@host:/path/repo/] [--dry-run] [--no-cache]``
  — record a version (every file hashed, through the database's
  quick-signature cache unless ``--no-cache``) and, with ``--destination``,
  push it.
- ``create <db> [--destination ...] [--dry-run] [--no-cache]`` — record a
  version only (``--destination`` is consulted for the version number only).
- ``push <db> --destination ... [--version N]`` — send a version's objects
  (only those not already there) and the manifests of the kept versions the
  repository then holds completely; a kept version that stays unrestorable
  is reported (NOTICE) and makes the exit status 1.
- ``list [<db>] [--destination ...]`` — the versions kept locally and in the
  repository.
- ``verify <db> --destination ... [--version N] [--checksum]`` — check the
  repository holds every object of a version (presence and size; with
  ``--checksum`` content too, which reads every object on both sides; a
  restore always checks content).
- ``restore --destination ... --target <dir> [--version N] [--keep-cache]``
  — rebuild a version's tree from the repository into an empty directory,
  hashing every object against its name first and reporting its progress
  throughout; nothing of the database is needed, and the restored tree
  keeps the version's manifest under ``backup/``.

Every command reports its progress and narration on stderr, rsync's own
progress included; stdout carries what a command states as its result:
the version summary of ``backup`` and ``create``, the listing of ``list``,
the findings of ``verify`` — each line written out at once, so the two
streams keep their order when they are redirected into one. Every
subcommand takes ``--quiet``: the reporting is off, stderr carries errors
alone, and the command still states its outcome on stdout.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
import sys

from stellarlib.database.transfer.backup import (
    create_backup,
    list_backups,
    push_backup,
    restore_backup,
    verify_backup,
)
from stellarlib.exceptions import DataIntegrityError, RsyncError
from stellarlib.progress import say, say_err


def _log(args: argparse.Namespace) -> Callable[[str], None] | None:
    """The log a subcommand reports through: off under ``--quiet``."""
    return None if args.quiet else say_err


def _cmd_backup(args: argparse.Namespace) -> int:
    version = create_backup(
        args.database,
        destination=args.destination,
        dry_run=args.dry_run,
        cache=not args.no_cache,
        log=_log(args),
    )
    say(("planned " if args.dry_run else "") + version.summary())
    if args.destination is not None and not args.dry_run:
        report = push_backup(
            args.database, args.destination, version=version.number, log=_log(args)
        )
        if args.quiet:
            say(report.summary())  # the reporting carries it otherwise
        return 0 if not report.unrestorable else 1
    return 0


def _cmd_create(args: argparse.Namespace) -> int:
    version = create_backup(
        args.database,
        destination=args.destination,
        dry_run=args.dry_run,
        cache=not args.no_cache,
        log=_log(args),
    )
    say(("planned " if args.dry_run else "") + version.summary())
    return 0


def _cmd_push(args: argparse.Namespace) -> int:
    report = push_backup(args.database, args.destination, version=args.version, log=_log(args))
    if args.quiet:
        say(report.summary())  # the reporting carries it otherwise
    return 0 if not report.unrestorable else 1


def _cmd_list(args: argparse.Namespace) -> int:
    if args.database is None and args.destination is None:
        print("error: give a database and/or --destination", file=sys.stderr)
        return 2
    say(list_backups(args.database, args.destination, log=_log(args)))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    report = verify_backup(
        args.database,
        args.destination,
        version=args.version,
        checksum=args.checksum,
        log=_log(args),
    )
    if args.quiet:
        say(report.summary())  # the reporting carries it otherwise
    for name in report.missing:
        say(f"  missing: {name}")
    for name in report.size_mismatches:
        say(f"  size mismatch: {name}")
    for name in report.checksum_mismatches:
        say(f"  checksum mismatch: {name}")
    for path in report.changed_locally:
        say(f"  not judgeable, changed locally since the version was recorded: {path}")
    return 0 if report.ok else 1


def _cmd_restore(args: argparse.Namespace) -> int:
    report = restore_backup(
        args.destination,
        args.target,
        version=args.version,
        keep_cache=args.keep_cache,
        log=_log(args),
    )
    if args.quiet:
        say(report.summary())  # the reporting carries it otherwise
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
        help="do not report progress and narration; errors and the command's "
        "result are still printed",
    )

    def database_arg(p: argparse.ArgumentParser) -> None:
        p.add_argument("database", type=Path, help="database root")

    def destination_arg(p: argparse.ArgumentParser, required: bool) -> None:
        p.add_argument(
            "--destination",
            required=required,
            default=None,
            help="rsync destination of the repository, e.g. user@host:/path/backups/stellarlib/",
        )

    def version_arg(p: argparse.ArgumentParser) -> None:
        p.add_argument("--version", type=int, default=None, help="default: the newest")

    def recording_args(p: argparse.ArgumentParser) -> None:
        database_arg(p)
        destination_arg(p, required=False)
        p.add_argument(
            "--dry-run", action="store_true", help="report the version, write and send nothing"
        )
        p.add_argument(
            "--no-cache",
            action="store_true",
            help="bypass the database's quick-signature cache: every file is read and hashed "
            "(the default serves an unchanged file's sha256 from the cache, as a scan does)",
        )
        p.set_defaults(func=_cmd_backup)

    backup = sub.add_parser("backup", parents=[common], help="record a version and push it")
    recording_args(backup)

    create = sub.add_parser("create", parents=[common], help="record a version under <db>/backup/")
    recording_args(create)
    create.set_defaults(func=_cmd_create)  # --destination is for the version number only

    push = sub.add_parser(
        "push", parents=[common], help="send a version's objects and the manifests"
    )
    database_arg(push)
    destination_arg(push, required=True)
    version_arg(push)
    push.set_defaults(func=_cmd_push)

    listing = sub.add_parser(
        "list", parents=[common], help="list the versions kept locally and remotely"
    )
    listing.add_argument("database", type=Path, nargs="?", default=None)
    destination_arg(listing, required=False)
    listing.set_defaults(func=_cmd_list)

    verify = sub.add_parser(
        "verify", parents=[common], help="check a version against the repository"
    )
    database_arg(verify)
    destination_arg(verify, required=True)
    version_arg(verify)
    verify.add_argument(
        "--checksum",
        action="store_true",
        help="compare checksums instead of sizes: rsync reads every object of the "
        "version on both sides, so an object of the right size with other bytes is "
        "reported too",
    )
    verify.set_defaults(func=_cmd_verify)

    restore = sub.add_parser(
        "restore", parents=[common], help="rebuild a version from the repository"
    )
    destination_arg(restore, required=True)
    restore.add_argument("--target", type=Path, required=True, help="an empty or absent directory")
    version_arg(restore)
    restore.add_argument(
        "--keep-cache",
        action="store_true",
        help="copy the objects instead of moving them out of the pull cache",
    )
    restore.set_defaults(func=_cmd_restore)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (
        NotADirectoryError,
        FileExistsError,
        FileNotFoundError,
        DataIntegrityError,
        RsyncError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
