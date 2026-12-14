"""Backup: versioned cold backups of a database over rsync alone.

A backup repository is a directory any rsync can reach — a local path,
``user@host:/path/``, an rsync module — holding two append-only parts:

- ``objects/``: the data, content-addressed. Every file's bytes are stored
  once under ``objects/<sha256[:2]>/<sha256>``; a file that never changes is
  never sent twice, and two files with the same bytes share one object.
- ``versions/vNNNNNNN/manifest.json``: one complete listing of the database
  per backup — the path, size and sha256 of every file — so any version
  restores from the objects alone, whatever later versions added.

Nothing on the receiving side but rsync is needed. A push is a dry run of
the object rsync (which names the objects the repository lacks), a hash of
exactly those staged objects against their names, the object rsync itself
(with ``--size-only``, so that an object already present is skipped and a
truncated one repaired), and the sync of every version manifest; a
verification is the dry run alone (by size; on request by checksum,
which reads every object on both sides), and a restore pulls the manifest
and the objects one version references through ``--files-from`` (rsync's
own progress shown), checks each against its own name, and puts the tree
in place — nothing of the database is needed, so any pushed version
restores after the loss of the whole database. Every long phase —
hashing a version's files, pre-send sha256 checks, object pushes and
pulls, checksum verifications, and restore verification and placement —
reports when it starts and ends (with elapsed seconds) and logs periodic
progress every half minute inside loops and streams; every function takes
``log=None`` to turn that reporting off, errors and warnings excepted. The
sending side keeps only the manifests
under ``<db>/backup/`` and stages one version's objects as hard links into
the database, so a backup costs no local space beyond the manifest. The
tool state inside the database (``backup/``, ``export/``, ``.staging``,
``.restore-cache``), the signature cache and the logs a run leaves directly
under the root (``.log``, ``.err``, ``.out``) are not backed up and are
named in every manifest; nothing inside the product directories is ever
left out.

Invariants:

1. Objects are immutable and true: a push never rewrites an object of the
   right size, never stores one whose staged bytes do not hash to its name
   (a file rewritten since its version was recorded stops the push), and
   never rewrites a version's manifest — nor publishes the manifest of a
   kept version whose objects the repository does not hold.
2. A restore verifies every object against its sha256 before any file is
   put in place, and never writes into a non-empty target.
3. Every byte of the backup is a verbatim copy of a database file; the
   manifest records nothing else about the database — a restored tree is
   the database as it was, root artifacts included, logs aside.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import IO

from stellarlib._version import __version__
from stellarlib.database.signature_cache import SIGNATURE_CACHE_NAME, SignatureCache, active_cache
from stellarlib.exceptions import DataIntegrityError, RsyncError
from stellarlib.integrity import sha256_file
import stellarlib.progress as progress_mod
from stellarlib.progress import Progress, child_stdout, reporter, say_err

__all__ = [
    "BackupPushReport",
    "BackupVerifyReport",
    "BackupVersion",
    "RestoreReport",
    "create_backup",
    "latest_version",
    "list_backups",
    "push_backup",
    "remote_versions",
    "restore_backup",
    "verify_backup",
]

FORMAT = "stellarlib-backup/1"
_VERSION_DIR = re.compile(r"v(\d{7})$")
_SHA256 = re.compile(r"[0-9a-f]{64}")
#: the backup's own state, the transfer plans and the merge staging inside
#: the database root — tool state, never data
_EXCLUDED_TOP = ("backup", "export", ".staging", ".restore-cache")
#: a cache directly under the root that the first scan regenerates;
#: anchored to the root on purpose — a product file is never left out
_EXCLUDED_FILES = (SIGNATURE_CACHE_NAME,)
#: a redirected output stream of a run, directly under the root: it helps
#: no reproduction. Anchored to the root on purpose — a product file is
#: never left out whatever its name
_LOG_SUFFIXES = (".log", ".err", ".out")
_CHUNK = 1 << 22


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- small pieces -----------------------------------------------------------------


def _rsync() -> str:
    if shutil.which("rsync") is None:
        raise FileNotFoundError("rsync is not on PATH; the backup channel needs it on both ends")
    return "rsync"


def _run(command: list[str], *, log: Callable[[str], None]) -> subprocess.CompletedProcess:
    log(" ".join(command))
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RsyncError(f"rsync failed ({exc.returncode}): {exc.stderr.strip()}") from exc


def _destination(destination: str) -> str:
    """A repository path with exactly one trailing slash."""
    return destination.rstrip("/") + "/"


def _state_root(database: str | Path) -> Path:
    return Path(database) / "backup"


def _versions_root(database: str | Path) -> Path:
    return _state_root(database) / "versions"


def _version_name(version: int) -> str:
    return f"v{version:07d}"


def _object_rel(sha256: str) -> str:
    """An object's path inside ``objects/`` (the rsync ``--files-from`` form)."""
    return f"{sha256[:2]}/{sha256}"


def _object_path(sha256: str) -> Path:
    return Path("objects") / _object_rel(sha256)


def _read_manifest(path: Path) -> dict:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("format") != FORMAT:
        raise DataIntegrityError(f"{path}: format {manifest.get('format')!r} is not {FORMAT!r}")
    return manifest


def _tree_paths(manifest: dict) -> list[tuple[str, str, int]]:
    """(sha256, path, size) of a manifest's files, every path confined to the
    tree the restore writes (a manifest is data read back from a repository)."""
    entries = []
    for entry in manifest["files"]:
        sha, rel = entry["sha256"], entry["path"]
        if (
            not _SHA256.fullmatch(sha)
            or rel.startswith("/")
            or ".." in rel.split("/")
            or "\\" in rel
        ):
            raise DataIntegrityError(
                f"version {manifest['version']}: malformed manifest entry {entry!r}"
            )
        entries.append((sha, rel, entry["size_bytes"]))
    return entries


def local_versions(database: str | Path) -> list[int]:
    """Version numbers whose manifest is kept under ``<db>/backup/``."""
    root = _versions_root(database)
    if not root.is_dir():
        return []
    found = []
    for child in root.iterdir():
        match = _VERSION_DIR.match(child.name)
        if match and (child / "manifest.json").is_file():
            found.append(int(match.group(1)))
    return sorted(found)


def latest_version(database: str | Path) -> int | None:
    """The newest version kept locally, or None."""
    versions = local_versions(database)
    return versions[-1] if versions else None


def read_local_manifest(database: str | Path, version: int) -> dict:
    return _read_manifest(_versions_root(database) / _version_name(version) / "manifest.json")


# -- the repository as seen from here ----------------------------------------------


def _repository_reachable(destination: str, *, log: Callable[[str], None]) -> bool:
    """True when rsync can list the repository root."""
    result = subprocess.run(
        [_rsync(), "--list-only", _destination(destination)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return True
    log(f"rsync could not list {destination}: {result.stderr.strip()}")
    return False


def remote_versions(destination: str, *, log: Callable[[str], None] | None = say_err) -> list[int]:
    """Version numbers whose manifest the repository holds.

    Parameters
    ----------
    destination : str
        The backup repository (any path rsync reaches).
    log : callable or None, optional
        Called with one line per report; ``None`` turns the reporting off.
    """
    dest = _destination(destination)
    log = reporter(log)
    if not _repository_reachable(dest, log=log):
        raise NotADirectoryError(
            f"{destination} is not reachable by rsync; a new repository directory has to be "
            "created first"
        )
    result = subprocess.run(
        [_rsync(), "-r", "--list-only", f"{dest}versions/"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        if result.returncode == 23 and "No such file or directory" in result.stderr:
            return []  # a repository without a versions/ yet
        # anything else (a dropped connection, permissions) is not "no versions"
        raise RsyncError(
            f"rsync could not list {dest}versions/ (exit {result.returncode}): "
            f"{result.stderr.strip()}"
        )
    found = []
    for line in result.stdout.splitlines():
        name = line.split()[-1] if line.split() else ""
        match = re.match(r"v(\d{7})/manifest\.json$", name)
        if match:
            found.append(int(match.group(1)))
    return sorted(set(found))


def remote_manifests(
    destination: str,
    versions: list[int],
    *,
    log: Callable[[str], None] | None = say_err,
) -> dict[int, dict]:
    """The manifests of the given versions, fetched from the repository with
    one rsync (every manifest is small; one connection serves them all).

    Parameters
    ----------
    destination : str
        The backup repository (any path rsync reaches).
    versions : list of int
        The version numbers whose manifests are fetched; none means an
        empty result.
    log : callable or None, optional
        Called with one line per report; ``None`` turns the reporting off.
    """
    if not versions:
        return {}
    log = reporter(log)
    dest = _destination(destination)
    with tempfile.TemporaryDirectory(prefix="stellarlib-backup-") as tmp:
        target = Path(tmp) / "versions"
        _run([_rsync(), "-a", f"{dest}versions/", f"{target}/"], log=log)
        return {
            number: _read_manifest(target / _version_name(number) / "manifest.json")
            for number in versions
        }


# -- create -------------------------------------------------------------------------


@dataclass
class BackupVersion:
    """One version: its manifest and how it differs from its parent."""

    number: int
    manifest_path: Path | None
    manifest: dict

    @property
    def version(self) -> int:
        """The version number."""
        return self.number

    def summary(self) -> str:
        """A short human summary of the version and its change against its parent."""
        m = self.manifest
        line = (
            f"version {self.number} of {m['source']['database']}: "
            f"{m['totals']['files']} files, {m['totals']['bytes']:,} bytes, "
            f"{m['totals']['objects']} objects"
        )
        changes = m.get("changes")
        if changes is None:
            return line + " (no parent)"
        return line + (
            f"; vs version {m['parent']}: {changes['added']} added, "
            f"{changes['removed']} removed, {changes['modified']} modified, "
            f"{changes['unchanged']} unchanged ({changes['bytes_changed']:,} bytes to send)"
        )


def _collect_targets(root: Path) -> tuple[list[tuple[Path, Path, int]], list[str]]:
    """Walk ``root`` once to collect ``(path, rel, size)`` targets and skipped entries."""
    targets: list[tuple[Path, Path, int]] = []
    skipped: list[str] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if rel.parts[0] in _EXCLUDED_TOP:
            continue
        if path.is_symlink() and not path.is_file():
            skipped.append(f"{rel.as_posix()} (symlink)")
            continue
        if not path.is_file():
            continue
        if rel.as_posix() in _EXCLUDED_FILES:
            skipped.append(f"{rel.as_posix()} (cache)")
            continue
        if len(rel.parts) == 1 and path.suffix in _LOG_SUFFIXES:
            skipped.append(f"{rel.as_posix()} (log)")
            continue
        targets.append((path, rel, path.stat().st_size))
    return targets, skipped


def _scan(
    root: Path, *, cache: SignatureCache | None, log: Callable[[str], None]
) -> tuple[list[dict], list[str], int]:
    """Every backed-up file with its sha256; the skipped entries; bytes seen.

    Parameters
    ----------
    root : pathlib.Path
        The database root walked.
    cache : SignatureCache or None
        The quick-signature cache each file's sha256 is served through
        when one is given; without one, every file is read.
    log : callable
        Called with one line per report.
    """
    targets, skipped = _collect_targets(root)
    total = sum(size for _, _, size in targets)
    how = "through the quick-signature cache" if cache is not None else "by reading every file"
    log(f"hashing {len(targets)} files, {total:,} bytes, under {root} ({how})")
    progress = Progress(log, "hashed", "files", total=len(targets), total_bytes=total)
    files: list[dict] = []
    for path, rel, size in targets:
        before = progress.size
        digest = (
            cache.sha256(path, on_bytes=progress.advance)
            if cache is not None
            else sha256_file(path, chunk_size=_CHUNK, on_bytes=progress.advance)
        )
        files.append({"path": rel.as_posix(), "size_bytes": size, "sha256": digest})
        progress.finish_item(size, before)
    log(f"hashed {len(files)} files, {total:,} bytes, under {root} ({how}) in {progress.seconds} s")
    return files, skipped, total


def _changes(files: list[dict], parent: dict | None) -> dict | None:
    if parent is None:
        return None
    before = {f["path"]: f for f in parent["files"]}
    after = {f["path"]: f for f in files}
    added = [p for p in after if p not in before]
    removed = [p for p in before if p not in after]
    modified = [p for p in after if p in before and before[p]["sha256"] != after[p]["sha256"]]
    return {
        "added": len(added),
        "removed": len(removed),
        "modified": len(modified),
        "unchanged": len(after) - len(added) - len(modified),
        "bytes_changed": sum(after[p]["size_bytes"] for p in added + modified),
        "paths_added": sorted(added),
        "paths_removed": sorted(removed),
        "paths_modified": sorted(modified),
    }


def create_backup(
    database: str | Path,
    *,
    destination: str | None = None,
    dry_run: bool = False,
    cache: bool | SignatureCache = True,
    log: Callable[[str], None] | None = say_err,
) -> BackupVersion:
    """Record one version: hash every file and write its manifest under
    ``<db>/backup/versions/``; nothing is sent to any repository
    (:func:`push_backup` does that).

    The hashing goes through the same entry every scan of the database
    uses (:mod:`stellarlib.database.signature_cache`). The manifest
    carries the digests and says nothing about which way produced them.
    The version number is one past the newest manifest held locally and,
    when a repository is given, in the repository (checked for
    reachability before anything is read).

    Parameters
    ----------
    database : str or pathlib.Path
        The database recorded.
    destination : str or None, optional
        The backup repository (any path rsync reaches) consulted for the
        version number; without one, only the manifests kept locally
        count.
    dry_run : bool, optional
        Compute everything and write nothing — no manifest, and not the
        cache file.
    cache : bool or SignatureCache, optional
        ``True`` (the default) serves each file's sha256 from the
        database's quick-signature cache — one ``stat`` for a file
        unchanged since it was last hashed, a full read otherwise — and
        records what it computes for the next scan; ``False`` reads every
        file; a :class:`~stellarlib.database.signature_cache.SignatureCache`
        instance is used as given.
    log : callable or None, optional
        Called with one line per report; ``None`` turns the reporting off.
    """
    log = reporter(log)
    root = Path(database)
    if not root.is_dir():
        raise NotADirectoryError(f"{root} is not a database directory")
    remote = remote_versions(destination, log=log) if destination is not None else []
    active, own = active_cache(root, cache, writable=not dry_run)
    files, skipped, total = _scan(root, cache=active, log=log)
    parent_number = latest_version(root)
    parent = read_local_manifest(root, parent_number) if parent_number is not None else None
    number = max((parent_number or 0) + 1, (max(remote, default=0)) + 1)
    shas = {f["sha256"] for f in files}
    manifest = {
        "format": FORMAT,
        "version": number,
        "created_at": _utc_now_iso(),
        "source": {
            "database": str(root),
            "host": socket.gethostname(),
            "stellarlib_version": __version__,
        },
        "parent": parent_number,
        "excluded": [f"{name}/" for name in _EXCLUDED_TOP]
        + list(_EXCLUDED_FILES)
        + [f"/*{suffix}" for suffix in _LOG_SUFFIXES],
        "skipped": skipped,
        "changes": _changes(files, parent),
        "totals": {
            "files": len(files),
            "bytes": total,
            "objects": len(shas),
        },
        "files": files,
    }
    path = None
    if not dry_run:
        path = _versions_root(root) / _version_name(number) / "manifest.json"
        if path.exists():
            raise FileExistsError(f"{path} already exists; a version is never rewritten")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(manifest, indent=1, ensure_ascii=True) + "\n")
        log(f"wrote {path}")
    if own is not None:
        own.save_if_dirty()
    return BackupVersion(number=number, manifest_path=path, manifest=manifest)


# -- objects ------------------------------------------------------------------------


def _object_names(manifest: dict) -> set[str]:
    """The sha256 names of the objects a manifest references."""
    return {entry["sha256"] for entry in manifest["files"]}


def _stage_objects(
    database: str | Path, manifest: dict, staging: Path, *, log: Callable[[str], None]
) -> list[str]:
    """Hard-link every object the version references into ``staging/objects``
    (a copy where the filesystem refuses the link), so one rsync sends them.
    Returns the paths the version names whose file is no longer in the
    database: their bytes cannot be staged."""
    return sorted(_stage_union(database, {0: manifest}, staging, log=log)[1])


def _stage_union(
    database: str | Path, manifests: dict[int, dict], staging: Path, *, log: Callable[[str], None]
) -> tuple[set[str], list[str]]:
    """Hard-link every object any of the manifests references into
    ``staging/objects`` (a copy where the filesystem refuses the link), so
    one rsync sends them.

    Returns the objects staged and the paths the manifests name whose file
    is no longer in the database — an object is left out only when no
    path of any manifest holds its bytes any more.
    """
    root = Path(database)
    objects = staging / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    size_of: dict[str, int] = {}
    for manifest in manifests.values():
        for entry in manifest["files"]:
            size_of.setdefault(entry["sha256"], entry["size_bytes"])
    progress = Progress(
        log, "staged", "objects", total=len(size_of), total_bytes=sum(size_of.values())
    )
    staged: set[str] = set()
    gone: list[str] = []
    linked = copied = 0
    for manifest in manifests.values():
        for entry in manifest["files"]:
            sha = entry["sha256"]
            if sha in staged:
                continue
            source = root / entry["path"]
            target = staging / _object_path(sha)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(source, target)
                linked += 1
            except FileNotFoundError:
                gone.append(entry["path"])
                continue
            except OSError:
                shutil.copyfile(source, target)
                copied += 1
            staged.add(sha)
            progress.step(entry["size_bytes"])
    log(
        f"staged {linked} object(s) by hard link, {copied} by copy, under {staging} "
        f"in {progress.seconds} s"
    )
    return staged, sorted(set(gone))


def _clean_staging(database: str | Path) -> Path:
    staging = _state_root(database) / ".staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    return staging


def _drain_lines(stream: IO[str], sink: queue.Queue[str | None]) -> None:
    try:
        for line in stream:
            sink.put(line)
    finally:
        stream.close()
        sink.put(None)


def _drain_text(stream: IO[str], sink: list[str]) -> None:
    try:
        sink.append(stream.read())
    finally:
        stream.close()


def _parse_itemize_object(line: str, size_of: dict[str, int]) -> tuple[bool, int | None]:
    """Classify one rsync itemized line: ``(is_mismatch, object_bytes_or_None)``."""
    if len(line) < 2 or line[1] != "f" or line[0] not in "<>.":
        return False, None
    parts = line.split(maxsplit=1)
    size = size_of.get(parts[1].split("/")[-1]) if len(parts) == 2 else None
    return line[0] in "<>", size


class _VerifyTracker:
    """Track streamed rsync verify lines and emit progress or heartbeats."""

    def __init__(
        self,
        *,
        size_of: dict[str, int],
        mode: str,
        log: Callable[[str], None],
        clock: Callable[[], float],
    ) -> None:
        self._size_of = size_of
        self._total = len(size_of)
        self._total_bytes = sum(size_of.values())
        self._mode = mode
        self._log = log
        self._clock = clock
        self._started = clock()
        self._last_reported = self._started
        self._checked = 0
        self._checked_bytes = 0
        self._last_count = 0
        self.mismatches: list[str] = []

    def next_timeout(self) -> float | None:
        interval = progress_mod.PROGRESS_EVERY
        if interval <= 0:
            return None
        return max(0.0, interval - (self._clock() - self._last_reported))

    def on_timeout(self) -> None:
        now = self._clock()
        elapsed = int(now - self._started)
        if self._checked > self._last_count:
            self._log(
                f"verified {self._checked} of {self._total} objects "
                f"({self._checked_bytes:,} of {self._total_bytes:,} bytes) in {elapsed} s"
            )
            self._last_count = self._checked
        else:
            note = f" ({self._checked} of {self._total} reported)" if self._checked else ""
            self._log(f"verifying {self._total} objects by {self._mode}{note}, {elapsed} s elapsed")
        self._last_reported = now

    def on_line(self, raw: str) -> None:
        line = raw.rstrip("\r\n")
        is_mismatch, obj_bytes = _parse_itemize_object(line, self._size_of)
        if is_mismatch:
            self.mismatches.append(line)
        if obj_bytes is None:
            return
        self._checked += 1
        self._checked_bytes += obj_bytes
        now = self._clock()
        if now - self._last_reported >= progress_mod.PROGRESS_EVERY:
            self._log(
                f"verified {self._checked} of {self._total} objects "
                f"({self._checked_bytes:,} of {self._total_bytes:,} bytes) "
                f"in {int(now - self._started)} s"
            )
            self._last_count = self._checked
            self._last_reported = now

    @property
    def elapsed(self) -> int:
        return int(self._clock() - self._started)


def _run_verify_rsync(
    command: list[str],
    *,
    size_of: dict[str, int],
    checksum: bool,
    log: Callable[[str], None],
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Run the verify dry-run rsync, streaming stdout while draining stderr,
    and emitting periodic progress or elapsed-time heartbeats."""
    mode = "checksum" if checksum else "size"
    log(" ".join(command))
    log(f"verifying {len(size_of)} objects ({sum(size_of.values()):,} bytes) by {mode}")
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines_q: queue.Queue[str | None] = queue.Queue()
    stderr_chunks: list[str] = []
    stdout_thread = threading.Thread(target=_drain_lines, args=(proc.stdout, lines_q), daemon=True)
    stderr_thread = threading.Thread(
        target=_drain_text, args=(proc.stderr, stderr_chunks), daemon=True
    )
    stdout_thread.start()
    stderr_thread.start()

    tracker = _VerifyTracker(size_of=size_of, mode=mode, log=log, clock=clock)
    while True:
        try:
            item = lines_q.get(timeout=tracker.next_timeout())
        except queue.Empty:
            tracker.on_timeout()
            continue
        if item is None:
            break
        tracker.on_line(item)

    stdout_thread.join()
    stderr_thread.join()
    rc = proc.wait()
    if rc != 0:
        raise RsyncError(f"rsync failed ({rc}): {''.join(stderr_chunks).strip()}")
    log(f"verified {len(size_of)} objects by {mode} in {tracker.elapsed} s")
    return tracker.mismatches


def _object_rsync(
    staging: Path,
    destination: str,
    *,
    dry_run: bool,
    log: Callable[[str], None],
    checksum: bool = False,
    size_of: dict[str, int] | None = None,
) -> list[str]:
    """The object rsync: a real push (progress shown), or a dry run whose
    itemized output names every object missing or of a different size.

    The itemized lines are the receiver's: ``<f...`` when the repository
    is a remote destination, ``>f...`` when it is a local directory.

    Parameters
    ----------
    staging : pathlib.Path
        The directory holding ``objects/``, the staged objects to send.
    destination : str
        The backup repository (any path rsync reaches).
    dry_run : bool
        Name the objects the repository lacks or holds at another size,
        and send nothing.
    log : callable
        Called with one line per report.
    checksum : bool, optional
        Compare whole-file checksums instead of sizes — rsync then reads
        every object on both sides — so that an object of different
        content is named too.
    size_of : (dict of str to int) or None, optional
        The objects' known sizes keyed by sha256; with a dry run, the
        rsync's output is then streamed with progress reporting instead
        of captured.
    """
    itemize = "-ii" if (dry_run and checksum and size_of is not None) else "-i"
    command = [
        _rsync(),
        "-a",
        "-W",  # an object is an immutable whole file: no delta ever applies
        *(["-c"] if checksum else ["--size-only"]),
        *(["-n", itemize] if dry_run else ["--progress"]),
        f"{staging / 'objects'}/",
        f"{_destination(destination)}objects/",
    ]
    if dry_run and size_of is not None:
        return _run_verify_rsync(command, size_of=size_of, checksum=checksum, log=log)
    log(" ".join(command))
    if not dry_run:
        started = time.monotonic()
        # rsync's own --progress output is reporting too
        try:
            subprocess.run(command, check=True, stdout=child_stdout(log))
        except subprocess.CalledProcessError as exc:
            # nothing was captured: rsync's stderr is the user's own
            raise RsyncError(f"rsync failed ({exc.returncode})") from exc
        log(f"push finished in {int(time.monotonic() - started)} s")
        return []
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise RsyncError(f"rsync failed ({result.returncode}): {result.stderr.strip()}")
    return [line for line in result.stdout.splitlines() if line[:1] in "<>" and line[1:2] == "f"]


# -- push ---------------------------------------------------------------------------


@dataclass
class BackupPushReport:
    """What one push sent, and which locally kept versions it left
    unpublished or unrestorable in the repository."""

    version: int
    objects_sent: int = 0
    unrestorable: list[int] = field(default_factory=list)

    def summary(self) -> str:
        """A short human summary of the push."""
        text = f"pushed version {self.version} ({self.objects_sent} object(s) sent)"
        if self.unrestorable:
            text += (
                f"; version(s) {', '.join(map(str, self.unrestorable))} stay unrestorable: "
                "objects they reference are neither in the repository nor in the database"
            )
        return text


def _changed_objects(names: list[str], staging: Path, *, log: Callable[[str], None]) -> list[str]:
    """The staged objects whose bytes do not hash to their names: the
    staging holds links to the database's files as they are now, and a
    file rewritten since its version was recorded is stored under the
    hash of its former content — an object no restore could accept."""
    if not names:
        log("checked 0 object(s) to send against their sha256")
        return []
    sized = [(name, (staging / "objects" / name).stat().st_size) for name in names]
    total_bytes = sum(size for _, size in sized)
    log(f"checking {len(sized)} object(s) to send ({total_bytes:,} bytes) against their sha256")
    progress = Progress(log, "checked", "objects", total=len(sized), total_bytes=total_bytes)
    changed = []
    for name, size in sized:
        before = progress.size
        if (
            sha256_file(staging / "objects" / name, chunk_size=_CHUNK, on_bytes=progress.advance)
            != name.split("/")[-1]
        ):
            changed.append(name)
        progress.finish_item(size, before)
    log(f"checked {len(sized)} object(s) to send against their sha256 in {progress.seconds} s")
    return changed


def push_backup(
    database: str | Path,
    destination: str,
    *,
    version: int | None = None,
    log: Callable[[str], None] | None = say_err,
) -> BackupPushReport:
    """Send the objects of one version and the manifests of every kept
    version the repository then holds completely.

    Every object any kept version references is staged; the dry run names
    those the repository lacks, and exactly those are hashed against
    their names before anything is written. For the version pushed, one
    file changed or removed since it was recorded stops the push (its
    recorded bytes are no longer in this database). For another kept
    version such an object is simply not sent, and that version is not
    made restorable by this push: its manifest is withheld when the
    repository does not hold it yet, so the repository never lists a
    version it cannot restore, and the version is reported under
    ``unrestorable``. Objects already there of the right size are not
    sent again; one of a different size is re-sent (a truncated object is
    repaired, since an object's name is its content's hash). A version
    number the repository already holds with another manifest — another
    database's — is refused rather than overwritten.

    Parameters
    ----------
    database : str or pathlib.Path
        The database that keeps the version's manifest under
        ``backup/versions/`` and holds the files the objects are staged
        from.
    destination : str
        The backup repository (any path rsync reaches).
    version : int or None, optional
        The version whose objects are sent; the newest one kept locally
        when omitted.
    log : callable or None, optional
        Called with one line per report; ``None`` turns the reporting
        off, the progress rsync prints for the send included.
    """
    log = reporter(log)
    root = Path(database)
    manifests = {n: read_local_manifest(root, n) for n in local_versions(root)}
    number = version if version is not None else max(manifests, default=None)
    if number is None:
        raise FileNotFoundError(f"{root} keeps no backup version; create one first")
    if number not in manifests:
        raise FileNotFoundError(f"{root} keeps no version {number}")
    dest = _destination(destination)
    # never rewrite a manifest the repository already holds
    held = [n for n in manifests if n in remote_versions(dest, log=log)]
    in_repository = remote_manifests(dest, held, log=None)
    foreign = [n for n in held if in_repository[n] != manifests[n]]
    if number in foreign:
        raise FileExistsError(
            f"version {number} in {destination} is another database's (its manifest "
            "differs); record this version with --destination so its number continues "
            "the repository's sequence"
        )
    staging = _clean_staging(root)
    try:
        staged, _ = _stage_union(root, manifests, staging, log=log)
        pending = [
            line.split()[-1] for line in _object_rsync(staging, destination, dry_run=True, log=log)
        ]
        changed = _changed_objects(pending, staging, log=log)
        lost = {sha for sha in _object_names(manifests[number]) if sha not in staged}
        lost.update(name.split("/")[-1] for name in changed)
        if lost:
            paths = [e["path"] for e in manifests[number]["files"] if e["sha256"] in lost]
            raise DataIntegrityError(
                f"version {number} cannot be pushed from {root}: "
                f"{len(lost)} file(s) it recorded changed or were removed since (first: "
                f"{', '.join(paths[:5])}), so their recorded bytes are no longer in "
                "this database; push a version from the database state that recorded it"
            )
        # the staging of another version may link a rewritten file: never
        # send bytes that are not what their object name says
        for name in changed:
            (staging / "objects" / name).unlink()
        send_count = len(pending) - len(changed)
        send_bytes = sum(
            (staging / "objects" / name).stat().st_size for name in pending if name not in changed
        )
        log(f"pushing {send_count} object(s), {send_bytes:,} bytes, to {destination}")
        _object_rsync(staging, destination, dry_run=False, log=log)
        # an object no file holds any more, or whose staged bytes are not
        # its name's, is in no version's reach after this push
        unavailable = set().union(*(_object_names(m) for m in manifests.values())) - staged
        unavailable.update(name.split("/")[-1] for name in changed)
        unrestorable = sorted(n for n, m in manifests.items() if _object_names(m) & unavailable)
        # a number the repository holds with another database's manifest is
        # never written over: that kept version stays unpublished here
        complete = [n for n in manifests if n not in unrestorable and n not in foreign]
        listing = staging / "manifests.txt"
        listing.write_text(
            "".join(f"{_version_name(n)}/manifest.json\n" for n in complete), encoding="utf-8"
        )
        _run(
            [
                _rsync(),
                "-a",
                f"--files-from={listing}",
                f"{_versions_root(root)}/",
                f"{dest}versions/",
            ],
            log=log,
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    for n in unrestorable:
        log(
            f"NOTICE version {n} is kept locally but cannot be made restorable from this "
            f"database: objects it references are neither in {destination} nor in {root} "
            "(their files changed or were removed since it was recorded); its manifest "
            + ("stays in the repository from an earlier push" if n in held else "was not sent")
        )
    for n in foreign:
        log(
            f"NOTICE version {n} is kept locally but the repository holds that number with "
            "another database's manifest; it was not sent"
        )
    report = BackupPushReport(
        version=number,
        objects_sent=len(pending) - len(changed),
        unrestorable=sorted([*unrestorable, *foreign]),
    )
    log(report.summary())
    return report


# -- verify -------------------------------------------------------------------------


@dataclass
class BackupVerifyReport:
    """The outcome of checking a version against the repository; object
    paths are relative to the repository's ``objects/``, paths under
    ``changed_locally`` to the database root."""

    version: int
    destination: str
    objects: int = 0
    missing: list[str] = field(default_factory=list)
    size_mismatches: list[str] = field(default_factory=list)
    checksum_mismatches: list[str] = field(default_factory=list)
    changed_locally: list[str] = field(default_factory=list)
    by_checksum: bool = False
    manifest_present: bool = True

    @property
    def ok(self) -> bool:
        """Whether the repository holds the whole version, every object
        judged."""
        return self.manifest_present and not (
            self.missing or self.size_mismatches or self.checksum_mismatches or self.changed_locally
        )

    def summary(self) -> str:
        """A short human summary of the verification outcome."""
        status = "OK" if self.ok else "FAILED"
        text = (
            f"verify version {self.version} against {self.destination}: {status} — "
            f"{self.objects} object(s) checked{' by checksum' if self.by_checksum else ' by size'}, "
            f"{len(self.missing)} missing, "
            f"{len(self.size_mismatches)} size mismatches"
        )
        if self.by_checksum:
            text += f", {len(self.checksum_mismatches)} checksum mismatches"
        if self.changed_locally:
            text += (
                f", {len(self.changed_locally)} not judgeable (the database's copy "
                "changed since the version was recorded)"
            )
        if not self.manifest_present:
            text += "; the version's manifest is not in the repository"
        return text


def verify_backup(
    database: str | Path,
    destination: str,
    *,
    version: int | None = None,
    checksum: bool = False,
    log: Callable[[str], None] | None = say_err,
) -> BackupVerifyReport:
    """Check that the repository holds every object of one version, and
    the version's manifest.

    By default every object must be present at the right size (a dry run
    of the object rsync; a restore is what checks content). The staged
    objects are links to the database's files as they are now, so an
    object whose local file was rewritten since the version was recorded
    can be judged against nothing: by its size when the rewrite changed
    the size (both modes), by its content when it did not (``checksum``
    only). It is reported under ``changed_locally`` and fails the
    verification without being charged to the repository.

    Parameters
    ----------
    database : str or pathlib.Path
        The database that keeps the version's manifest under
        ``backup/versions/`` and holds the files the objects are staged
        from.
    destination : str
        The backup repository (any path rsync reaches).
    version : int or None, optional
        The version checked; the newest one kept locally when omitted.
    checksum : bool, optional
        Compare whole-file checksums instead of sizes: the dry run reads
        every object of the version on both sides, and an object the
        repository holds with other bytes than the recorded sha256 is
        reported under ``checksum_mismatches``.
    log : callable or None, optional
        Called with one line per report; ``None`` turns the reporting
        off. The report carries every finding either way.
    """
    log = reporter(log)
    root = Path(database)
    number = version if version is not None else latest_version(root)
    if number is None:
        raise FileNotFoundError(f"{root} keeps no backup version; create one first")
    manifest = read_local_manifest(root, number)
    report = BackupVerifyReport(version=number, destination=destination, by_checksum=checksum)
    report.manifest_present = number in remote_versions(destination, log=log)
    staging = _clean_staging(root)
    try:
        report.changed_locally += _stage_objects(root, manifest, staging, log=log)
        size_of = {entry["sha256"]: entry["size_bytes"] for entry in manifest["files"]}
        report.objects = len(size_of)
        lines = _object_rsync(
            staging, destination, dry_run=True, log=log, checksum=checksum, size_of=size_of
        )
        to_hash: list[str] = []
        path_of: dict[str, str] = {}
        for entry in manifest["files"]:
            path_of.setdefault(entry["sha256"], entry["path"])
        for line in lines:
            flags, name = line.split(maxsplit=1)
            flags = flags[2:]  # past ">f": c checksum, s size, + absent
            if set(flags) == {"+"}:
                report.missing.append(name)
            elif (staging / "objects" / name).stat().st_size != size_of[name.split("/")[-1]]:
                # the staged link shows the file as it is now: of another
                # size than the version recorded, its bytes are not the ones
                # the manifest hashed, whatever the repository holds
                report.changed_locally.append(path_of[name.split("/")[-1]])
            elif "s" in flags:
                report.size_mismatches.append(name)
            else:
                to_hash.append(name)
        if to_hash:
            hash_bytes = sum((staging / "objects" / n).stat().st_size for n in to_hash)
            log(f"checking {len(to_hash)} mismatched object(s) ({hash_bytes:,} bytes) locally")
            progress = Progress(
                log, "checked", "objects", total=len(to_hash), total_bytes=hash_bytes
            )
            for name in to_hash:
                obj = staging / "objects" / name
                size = obj.stat().st_size
                before = progress.size
                if (
                    sha256_file(obj, chunk_size=_CHUNK, on_bytes=progress.advance)
                    == name.split("/")[-1]
                ):
                    report.checksum_mismatches.append(name)
                else:
                    report.changed_locally.append(path_of[name.split("/")[-1]])
                progress.finish_item(size, before)
            log(f"checked {len(to_hash)} mismatched object(s) locally in {progress.seconds} s")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    log(report.summary())
    return report


# -- restore ------------------------------------------------------------------------


@dataclass
class RestoreReport:
    """What one restore put in place."""

    version: int
    target: Path
    files: int = 0
    bytes: int = 0
    moved: int = 0
    copied: int = 0

    def summary(self) -> str:
        """A short human summary of the restore."""
        return (
            f"restored version {self.version} to {self.target}: {self.files} files, "
            f"{self.bytes:,} bytes ({self.moved} objects moved into place, {self.copied} copied)"
        )


def restore_backup(
    destination: str,
    target: str | Path,
    *,
    version: int | None = None,
    keep_cache: bool = False,
    log: Callable[[str], None] | None = say_err,
) -> RestoreReport:
    """Rebuild one version's tree under ``target`` from the repository.

    The manifest is fetched, the objects it references are pulled with
    ``--files-from``, every object is hashed against its name, and only
    then are files put in place — moved out of the pull cache beside the
    tree (one copy of the bytes), or copied when the cache is kept (then
    under ``<target>/.restore-cache``) for a later restore.
    Everything comes from the repository — the manifest included — so
    nothing of the database is needed: after the loss of the whole
    database any version it pushed still restores this way. The tree is
    built in a staging directory beside the target and renamed into
    place at the end, so a failed restore leaves no target behind; it
    keeps the version's manifest under ``<target>/backup/versions/``,
    so the restored database is that version for the tools (``verify``
    checks it against the repository, a later ``create`` counts its
    changes against it).

    Progress is logged: the pull runs with rsync's own ``--progress``; each
    phase — the pull, the verification, the placement — logs a line when
    it starts and one when it ends, with the seconds it took; and the two
    loops log every 30 seconds how many objects or files are done. A
    restore of tens of gigabytes runs for minutes and must show that it
    is moving.

    Parameters
    ----------
    destination : str
        The backup repository (any path rsync reaches).
    target : str or pathlib.Path
        The directory the version's tree is rebuilt in; it must be empty
        or absent, and appears complete or not at all.
    version : int or None, optional
        The version restored; the newest one the repository holds when
        omitted.
    keep_cache : bool, optional
        Keep the pull cache under ``<target>/.restore-cache`` for a later
        restore; by default each object is moved into place by its last
        use and the cache is removed.
    log : callable or None, optional
        Called with one line per report; ``None`` turns all of the
        reporting off, the progress rsync prints for the pull included.
    """
    log = reporter(log)
    dest = _destination(destination)
    held = remote_versions(dest, log=log)
    if version is not None and version not in held:
        raise FileNotFoundError(f"{destination} holds no version {version} (it holds {held})")
    number = version if version is not None else max(held, default=0)
    if number == 0:
        raise FileNotFoundError(f"{destination} holds no version")
    root = Path(target)
    if root.exists() and any(root.iterdir()):
        raise FileExistsError(f"{root} is not empty; a restore never overwrites")
    # the tree is built beside the target and renamed into place at the end,
    # so the target appears complete or not at all; a leftover of an
    # interrupted restore is swept here
    staging = root.parent / f".{root.name}.restoring"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        report = _restore_into(dest, number, staging, keep_cache=keep_cache, log=log)
        if root.exists():
            root.rmdir()  # empty: checked above
        os.replace(staging, root)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    report.target = root
    log(report.summary())
    return report


def _pull(
    dest: str,
    listing: Path,
    cache: Path,
    *,
    count: int,
    byte_total: int,
    log: Callable[[str], None],
) -> None:
    """Pull the objects named in ``listing`` into the pull cache, rsync's
    progress shown; a line says what is coming and one how long it took.

    A partial transfer (exit 23) is an object the repository lacks: the
    verification names it, and nothing has landed yet. The progress goes
    uncaptured to the stream :func:`~stellarlib.progress.child_stdout`
    picks — nowhere when the reporting is off; stderr is kept for the
    error message."""
    command = [
        _rsync(),
        "-a",
        "--progress",
        f"--files-from={listing}",
        f"{dest}objects/",
        f"{cache / 'objects'}/",
    ]
    log(" ".join(command))
    log(f"pulling {count} objects, {byte_total:,} bytes")
    started = time.monotonic()
    result = subprocess.run(
        command,
        check=False,
        stdout=child_stdout(log),
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode not in (0, 23):
        raise RsyncError(f"rsync failed ({result.returncode}): {result.stderr.strip()}")
    log(f"pull finished in {int(time.monotonic() - started)} s")


def _restore_into(
    dest: str, number: int, root: Path, *, keep_cache: bool, log: Callable[[str], None]
) -> RestoreReport:
    """Pull one version's manifest and objects under ``root``, verify, put
    the files in place and keep the version's manifest under
    ``root/backup/versions/``; ``root/.restore-cache`` is the pull cache."""
    cache = root / ".restore-cache"
    cache.mkdir()
    _run(
        [
            _rsync(),
            "-a",
            f"{dest}versions/{_version_name(number)}/",
            f"{cache / _version_name(number)}/",
        ],
        log=log,
    )
    manifest = _read_manifest(cache / _version_name(number) / "manifest.json")
    files = _tree_paths(manifest)
    objects = sorted({sha for sha, _, _ in files})
    # every file that holds an object's bytes has its size
    size_of = {sha: size for sha, _, size in files}
    pulled_bytes = sum(size_of.values())
    listing = cache / "objects.txt"
    listing.write_text("".join(f"{_object_rel(sha)}\n" for sha in objects), encoding="utf-8")
    _pull(dest, listing, cache, count=len(objects), byte_total=pulled_bytes, log=log)

    log(f"verifying {len(objects)} objects against their sha256")
    progress = Progress(log, "verified", "objects", total=len(objects), total_bytes=pulled_bytes)
    bad = []
    for sha in objects:
        pulled = cache / _object_path(sha)
        before = progress.size
        if (
            not pulled.is_file()
            or sha256_file(pulled, chunk_size=_CHUNK, on_bytes=progress.advance) != sha
        ):
            bad.append(sha)
        progress.finish_item(size_of[sha], before)
    if bad:
        raise DataIntegrityError(
            f"{len(bad)} object(s) of version {number} are missing or fail their sha256 in "
            f"{dest} (first: {bad[0]}); nothing was restored"
        )
    log(f"verified {len(objects)} objects in {progress.seconds} s")

    report = RestoreReport(version=number, target=root)
    log(f"placing {len(files)} files")
    progress = Progress(
        log, "placed", "files", total=len(files), total_bytes=sum(size for _, _, size in files)
    )
    # an object shared by several files is copied for every use but its last,
    # which moves it out of the cache
    remaining = Counter(sha for sha, _, _ in files)
    for sha, rel, size in files:
        source = cache / _object_path(sha)
        final = root / rel
        final.parent.mkdir(parents=True, exist_ok=True)
        remaining[sha] -= 1
        if keep_cache or remaining[sha] > 0:
            shutil.copyfile(source, final)
            report.copied += 1
        else:
            os.replace(source, final)
            report.moved += 1
        report.files += 1
        report.bytes += size
        progress.step(size)
    log(f"placed {len(files)} files in {progress.seconds} s")
    # the restored database is that version for the tools: its manifest is
    # kept where a recording would have written it (tool state, never part
    # of a version)
    kept = _versions_root(root) / _version_name(number)
    kept.mkdir(parents=True)
    shutil.copyfile(cache / _version_name(number) / "manifest.json", kept / "manifest.json")
    if not keep_cache:
        shutil.rmtree(cache)
    return report


# -- list ---------------------------------------------------------------------------


def list_backups(
    database: str | Path | None = None,
    destination: str | None = None,
    *,
    log: Callable[[str], None] | None = say_err,
) -> str:
    """A human listing of the versions kept locally and in the repository.

    Parameters
    ----------
    database : str or pathlib.Path or None, optional
        The database whose kept versions are listed; without one, only
        the repository is listed.
    destination : str or None, optional
        The backup repository (any path rsync reaches) whose versions
        are listed; without one, only the local versions are.
    log : callable or None, optional
        Called with one line per report; ``None`` turns the reporting off.
    """
    log = reporter(log)
    lines = []
    if database is not None:
        numbers = local_versions(database)
        lines.append(f"{database}: {len(numbers)} version(s) kept locally")
        lines.extend(
            "  " + BackupVersion(number, None, read_local_manifest(database, number)).summary()
            for number in numbers
        )
    if destination is not None:
        numbers = remote_versions(destination, log=log)
        lines.append(f"{destination}: {len(numbers)} version(s)")
        manifests = remote_manifests(destination, numbers, log=None)
        lines.extend(
            "  " + BackupVersion(number, None, manifests[number]).summary() for number in numbers
        )
    return "\n".join(lines)
