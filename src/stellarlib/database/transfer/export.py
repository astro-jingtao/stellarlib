"""Export a database selection as a transferable plan.

``export_database`` writes a declarative selection to
``<db>/export/<name>/``: the machine-readable ``transfer.json`` carrying
every file of every selected product with its recorded sha256 (the
MANIFEST's own evidence; parts fetched but unrecorded carry null —
``checksums="all"`` hashes them too at the cost of reading every
selected byte), the ``files.rsync`` and ``files.txt`` path tables, and
a README with the receiving procedure. The export travels with the
database (rsync from the database root carries it along); any subset of
product directories that lands on the other side is itself a legal
database for :func:`merge_database`.
"""

from __future__ import annotations

from collections.abc import Callable
import dataclasses
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import time

from stellarlib._version import __version__
from stellarlib.database.build import _apply_select
from stellarlib.database.manifest import read_manifest
from stellarlib.database.scan import scan_database
from stellarlib.database.signature_cache import SignatureCache
from stellarlib.integrity import sha256_file
from stellarlib.progress import Progress, child_stdout, reporter, say_err

__all__ = [
    "ExportResult",
    "VerifyReport",
    "export_database",
    "rsync_command",
    "run_rsync",
    "verify_transfer",
]


def _now_iso() -> str:

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclasses.dataclass
class ExportResult:
    """One written export plan."""

    database: Path
    outdir: Path
    plan: dict

    @property
    def products(self) -> int:
        """How many products the plan carries."""
        return len(self.plan["products"])


def _recorded_shas(directory: Path) -> dict[str, str]:
    """The manifest's recorded sha256 per part, keyed by part name (a
    part name is its path relative to the product directory)."""
    manifest = read_manifest(directory)
    return {
        name: entry["sha256"]
        for name, entry in (manifest.get("parts") or {}).items()
        if isinstance(entry, dict) and entry.get("sha256")
    }


def _gather_export_files(
    root: Path, present: list, selected: set[str]
) -> list[tuple[object, list[tuple[Path, str, int, str | None]]]]:
    collected = []
    for product in present:
        if product.design.directory_name not in selected:
            continue
        recorded = _recorded_shas(product.directory)
        files = [
            (
                path,
                path.relative_to(root).as_posix(),
                path.stat().st_size,
                recorded.get(path.relative_to(product.directory).as_posix()),
            )
            for path in sorted(product.directory.rglob("*"))
            if path.is_file()
        ]
        collected.append((product, files))
    return collected


def _collect_export_entries(
    collected: list[tuple[object, list[tuple[Path, str, int, str | None]]]],
    *,
    checksums: str,
    log: Callable[[str], None],
) -> tuple[list[dict], int, int]:
    unrecorded = [
        (path, size)
        for _, files in collected
        for path, _rel, size, recorded_sha in files
        if recorded_sha is None and checksums == "all"
    ]
    digests: dict[Path, str] = {}
    if unrecorded:
        unrecorded_bytes = sum(size for _, size in unrecorded)
        log(f"hashing {len(unrecorded)} unrecorded file(s) ({unrecorded_bytes:,} bytes)")
        hash_progress = Progress(
            log, "hashed", "files", total=len(unrecorded), total_bytes=unrecorded_bytes
        )
        for path, size in unrecorded:
            before = hash_progress.size
            digests[path] = sha256_file(path, on_bytes=hash_progress.advance)
            hash_progress.finish_item(size, before)
        log(f"hashed {len(unrecorded)} unrecorded file(s) in {hash_progress.seconds} s")

    entries = []
    total_bytes = 0
    total_files = 0
    for product, files in collected:
        file_entries = []
        for path, rel, size, recorded_sha in files:
            digest = digests[path] if (recorded_sha is None and checksums == "all") else recorded_sha
            file_entries.append({"path": rel, "size_bytes": size, "sha256": digest})
            total_bytes += size
            total_files += 1
        entries.append(
            {
                "product": product.design.directory_name,
                "family": product.design.family,
                "collection": product.design.collection,
                "label": product.design.label,
                "kind": product.design.kind,
                "state": product.state,
                "files": file_entries,
            }
        )
    return entries, total_files, total_bytes


def export_database(
    database: str | Path,
    select: list[str] | None = None,
    name: str = "selection",
    *,
    checksums: str = "recorded",
    log: Callable[[str], None] | None = say_err,
) -> ExportResult:
    """Write a selection of one database to ``<db>/export/<name>/``.

    ``select`` takes glob patterns over product paths (as in
    :func:`stellarlib.build_database`); a pattern matching no product is
    an error. Every file of every selected product is listed — data,
    manifests, and extracted content alike: extraction is local
    materialization state, never a selection condition. Shas come from
    the MANIFESTs as recorded; ``checksums="all"`` hashes the
    unrecorded files too, making the plan end-to-end verifiable at the
    cost of reading every selected byte. The scan and that hashing
    report their progress through ``log``; ``None`` turns it off.

    Parameters
    ----------
    database : str or pathlib.Path
        Root directory of the source database.
    select : (list of str) or None, optional
        Glob patterns over product paths restricting which products are
        exported.
    name : str, optional
        Subdirectory name under ``<db>/export/`` (default ``"selection"``).
    checksums : str, optional
        ``"recorded"`` (default) uses manifest sha256 values; ``"all"``
        hashes unrecorded files as well.
    log : callable or None, optional
        Line-oriented progress callback; ``None`` disables reporting.
    """

    log = reporter(log)
    root = Path(database)
    if not root.is_dir():
        raise NotADirectoryError(f"{root} is not a database directory")
    if checksums not in ("recorded", "all"):
        raise ValueError(
            f"checksums must be 'recorded' or 'all'; got {checksums!r}"
        )
    report = scan_database(
        root, cache=SignatureCache(root, writable=False), log=log
    )
    present = [p for p in report.products if p.directory is not None]
    selected = _apply_select(
        [p.design.directory_name for p in present], select
    )
    outdir = root / "export" / name
    if outdir.exists():
        raise FileExistsError(
            f"{outdir} already exists; choose another name or remove it"
        )

    collected = _gather_export_files(root, present, set(selected))
    entries, total_files, total_bytes = _collect_export_entries(
        collected, checksums=checksums, log=log
    )

    plan = {
        "stellarlib_version": __version__,
        "generated_at": _now_iso(),
        "products": entries,
        "totals": {
            "products": len(entries),
            "files": total_files,
            "bytes": total_bytes,
            "files_without_sha": sum(
                1 for e in entries for f in e["files"] if f["sha256"] is None
            ),
        },
    }

    outdir.mkdir(parents=True)
    plan_rel_dir = f"export/{name}"
    with open(outdir / "transfer.json", "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(plan, indent=2, ensure_ascii=True) + "\n")
    rsync_lines = [e["product"] for e in entries]
    rsync_lines.append(f"{plan_rel_dir}/transfer.json")
    with open(outdir / "files.rsync", "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(rsync_lines) + "\n")
    txt_lines = [f["path"] for e in entries for f in e["files"]]
    txt_lines.append(f"{plan_rel_dir}/transfer.json")
    with open(outdir / "files.txt", "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(txt_lines) + "\n")
    with open(outdir / "README.md", "w", encoding="utf-8", newline="\n") as fh:
        fh.write(_export_readme(root, name, plan))
    log(
        f"exported {len(entries)} product(s), {total_files} file(s), "
        f"{total_bytes:,} bytes to {outdir}"
    )
    return ExportResult(database=root, outdir=outdir, plan=plan)


def _export_readme(root: Path, name: str, plan: dict) -> str:
    return (
        f"# stellarlib database transfer: {name}\n"
        "\n"
        f"{plan['totals']['products']} product(s), "
        f"{plan['totals']['files']} file(s), "
        f"{plan['totals']['bytes']:,} bytes "
        f"({plan['totals']['files_without_sha']} file(s) without a recorded "
        "sha).\n"
        "\n"
        "## Sending\n"
        "\n"
        "```bash\n"
        f"rsync -ar --progress --files-from={root / 'export' / name / 'files.rsync'} "
        f"{root}/ user@host:/path/to/target-db/\n"
        "```\n"
        "\n"
        "`-r` is spelled out: files.rsync lists product directories, and "
        "under `--files-from` `-a` alone recurses into none of them.\n"
        "\n"
        "The same transport is assembled and run by the repository tool "
        f"(`tools/database/db_transfer.py rsync {root} --name {name} "
        "--destination user@host:/path/to/target-db/ --exec` in a stellarlib "
        "checkout).\n"
        "\n"
        "Without rsync: copy every path listed in files.txt from a matching "
        "tree into the target database root, or use the merge channel "
        "(`from stellarlib.database.transfer.merge import merge_database`).\n"
        "\n"
        "## Receiving\n"
        "\n"
        "1. the data lands under the target database root — any subset of "
        "product directories is itself a legal database;\n"
        "2. verify the copy — `python tools/database/db_transfer.py verify "
        f"<target-db> --plan <target-db>/export/{name}/transfer.json`; "
        "in library code `from stellarlib.database.transfer.export import "
        f"verify_transfer` and `verify_transfer(<target-db>, "
        f"<target-db>/export/{name}/transfer.json)`;\n"
        "3. import — `python tools/database/db_transfer.py merge "
        "<landed-copy> <target-db>`; in library code "
        "`merge_database(<landed-copy>, <target-db>)` — the default no-verify "
        "merge invalidates exactly the migrated files' signature-cache "
        "entries, so the next verify_database re-hashes them once; "
        "`--verify` (`verify=True`) hashes every copied part against its "
        "recorded sha256 during the merge instead.\n"
    )


# -- verify ---------------------------------------------------------------------


@dataclasses.dataclass
class VerifyReport:
    """The outcome of checking a database against an export plan."""

    database: Path
    plan_path: Path
    checked_files: int = 0
    missing: list[str] = dataclasses.field(default_factory=list)
    size_mismatches: list[str] = dataclasses.field(default_factory=list)
    sha_mismatches: list[str] = dataclasses.field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether every checked file verified."""
        return not (self.missing or self.size_mismatches or self.sha_mismatches)

    def summary(self) -> str:
        """The verification outcome as one human-readable block."""
        status = "OK" if self.ok else "FAILED"
        return (
            f"verify {self.database} against {self.plan_path}: {status} — "
            f"{self.checked_files} file(s) checked, {len(self.missing)} "
            f"missing, {len(self.size_mismatches)} size mismatches, "
            f"{len(self.sha_mismatches)} sha mismatches"
        )


def verify_transfer(
    database: str | Path,
    plan_path: str | Path,
    *,
    log: Callable[[str], None] | None = say_err,
) -> VerifyReport:
    """Check every recorded file of an export plan against a database.

    Files the plan carries a sha for are hashed; the rest (exported
    without ``checksums="all"`` from unrecorded files) are checked for
    presence and size. The pass says how much it is about to check,
    reports its progress while it runs, and says how long it took;
    ``log=None`` turns the reporting off — the report carries every
    finding either way.

    Parameters
    ----------
    database : str or pathlib.Path
        Root directory of the database to verify.
    plan_path : str or pathlib.Path
        Path to the ``transfer.json`` export plan.
    log : callable or None, optional
        Line-oriented progress callback; ``None`` disables reporting.
    """
    log = reporter(log)
    root = Path(database)
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    report = VerifyReport(database=root, plan_path=Path(plan_path))
    file_entries = [file_entry for entry in plan["products"] for file_entry in entry["files"]]
    total_bytes = sum(file_entry["size_bytes"] for file_entry in file_entries)
    log(f"verifying {len(file_entries)} file(s) ({total_bytes:,} bytes) against {plan_path}")
    progress = Progress(
        log, "verified", "files", total=len(file_entries), total_bytes=total_bytes
    )
    for file_entry in file_entries:
        rel = file_entry["path"]
        path = root / rel
        report.checked_files += 1
        before = progress.size
        if not path.is_file():
            report.missing.append(rel)
            progress.finish_item(file_entry["size_bytes"], before)
            continue
        if file_entry["size_bytes"] != path.stat().st_size:
            report.size_mismatches.append(rel)
        if (
            file_entry["sha256"]
            and sha256_file(path, on_bytes=progress.advance) != file_entry["sha256"]
        ):
            report.sha_mismatches.append(rel)
        progress.finish_item(file_entry["size_bytes"], before)
    log(f"verified {len(file_entries)} file(s) in {progress.seconds} s")
    return report


# -- rsync -----------------------------------------------------------------------


def rsync_command(database: str | Path, export_dir: str | Path, destination: str) -> str:
    """The transport command for one export (assembled, not run).

    ``-r`` is spelled out: ``files.rsync`` lists product directories, and
    under ``--files-from`` ``-a`` recurses into none of them on its own.
    ``--progress`` is the form every rsync carries (openrsync has no
    ``--info=`` flags).

    Parameters
    ----------
    database : str or pathlib.Path
        Root directory of the source database.
    export_dir : str or pathlib.Path
        Directory containing the export's ``files.rsync`` file.
    destination : str
        Target rsync destination (local path or ``user@host:/path/``).
    """
    database = Path(database)
    export_dir = Path(export_dir)
    return (
        f"rsync -ar --progress --files-from={export_dir / 'files.rsync'} "
        f"{database}/ {destination}"
    )


def run_rsync(
    database: str | Path,
    export_dir: str | Path,
    destination: str,
    *,
    log: Callable[[str], None] | None = say_err,
) -> None:
    """Execute the rsync transport (the command above, run as-is).

    The command is logged, then run with the progress rsync prints for
    its ``--progress`` following the reporting: standard error beside the
    default log, nowhere when ``log`` is ``None``. rsync's own errors stay
    on the inherited standard error; a failing run raises.

    Parameters
    ----------
    database : str or pathlib.Path
        Root directory of the source database.
    export_dir : str or pathlib.Path
        Directory containing the export's ``files.rsync`` file.
    destination : str
        Target rsync destination (local path or ``user@host:/path/``).
    log : callable or None, optional
        Line-oriented progress callback; ``None`` disables reporting.
    """
    if shutil.which("rsync") is None:
        raise FileNotFoundError(
            "rsync is not on PATH; use the copy channel (merge_database) "
            "instead"
        )
    database = Path(database)
    export_dir = Path(export_dir)
    command = [
        "rsync",
        "-ar",
        "--progress",
        f"--files-from={export_dir / 'files.rsync'}",
        f"{database}/",
        destination,
    ]
    log = reporter(log)
    log(" ".join(command))
    started = time.monotonic()
    subprocess.run(command, check=True, stdout=child_stdout(log))
    log(f"rsync finished in {int(time.monotonic() - started)} s")
