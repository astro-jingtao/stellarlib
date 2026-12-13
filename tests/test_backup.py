"""Cold backup tests: real rsync between two local directories (no network).

The repository is a temporary directory standing in for the remote one;
every code path that a remote repository exercises — the object push, the
manifest push, the dry-run verification, the ``--files-from`` pull — runs
through the same rsync commands.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest
from tools.database.db_backup import main

from stellarlib.database.signature_cache import SIGNATURE_CACHE_NAME, SignatureCache
from stellarlib.database.transfer.backup import (
    _object_path,
    _run_verify_rsync,
    _stage_objects,
    create_backup,
    list_backups,
    local_versions,
    push_backup,
    read_local_manifest,
    remote_manifests,
    remote_versions,
    restore_backup,
    verify_backup,
)
from stellarlib.exceptions import DataIntegrityError, RsyncError, StellarLibError
from stellarlib.integrity import sha256_file
from stellarlib.progress import Progress

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync is not on PATH")


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    """A small database-shaped tree with every kind of excluded entry."""
    root = tmp_path / "db"
    _write(root / "database.json", b'{"products": []}\n')
    _write(root / "README.md", b"# a database\n")
    _write(root / "signature_cache.json", b"{}\n")  # a cache: excluded
    _write(root / "build.log", b"fetched bosz/r500/m+0.00 ...\n")  # a run's output: excluded
    _write(root / "build.err", b"")  # excluded
    _write(root / "fetch.out", b"job output\n")  # excluded
    _write(root / ".staging" / "leftover", b"x")  # merge staging: excluded
    product = root / "bosz" / "r500" / "m+0.00"
    _write(product / "MANIFEST.json", b'{"family": "bosz"}\n')
    _write(product / "spec1.txt.gz", b"\x1f\x8b" + bytes(range(256)) * 40)
    _write(product / "spec1.txt", bytes(range(256)) * 90)
    _write(
        product / "duplicate.bin", b"\x1f\x8b" + bytes(range(256)) * 40
    )  # same bytes as spec1.txt.gz
    _write(root / "export" / "selection" / "transfer.json", b"{}\n")  # transfer plan: excluded
    return root


@pytest.fixture
def repository(tmp_path: Path) -> str:
    """An existing, empty repository directory (what a remote would have)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    return str(repo) + "/"


def _tree(root: Path) -> dict[str, str]:
    """path -> sha256 of every file under root."""
    return {
        p.relative_to(root).as_posix(): sha256_file(p)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _backed_up(database: Path) -> dict[str, str]:
    """The tree a backup of this database must reproduce (tool state aside)."""
    return {
        path: sha
        for path, sha in _tree(database).items()
        if path.split("/")[0] not in {"backup", "export", ".staging"}
        and path != SIGNATURE_CACHE_NAME
        and not ("/" not in path and path.endswith((".log", ".err", ".out")))
    }


def _object_count(repo: Path | str) -> int:
    return len([p for p in (Path(repo) / "objects").rglob("*") if p.is_file()])


#: what the stand-in rsync of a failing run prints on stderr
_DISK_FULL = "rsync: recv_generator: mkdir versions failed: No space left on device (28)"


def _failing_rsync(tmp_path: Path, monkeypatch, reason: str, *, when: str = "") -> None:
    """Put a stand-in ``rsync`` first on PATH that fails with ``reason`` on
    stderr and exit status 23 — for every call, or only for a call whose
    arguments hold ``when``; every other call goes to the real rsync."""
    real = shutil.which("rsync")
    assert real is not None
    standin = tmp_path / "bin"
    standin.mkdir()
    if when:
        body = (
            f'for arg in "$@"; do case "$arg" in *{when}) echo "{reason}" >&2; exit 23 ;; esac; done\n'
            f'exec "{real}" "$@"\n'
        )
    else:
        body = f'echo "{reason}" >&2\nexit 23\n'
    (standin / "rsync").write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
    (standin / "rsync").chmod(0o755)
    monkeypatch.setenv("PATH", f"{standin}{os.pathsep}{os.environ['PATH']}")


def _wrap_rsync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: str) -> None:
    """Wrap rsync on PATH, restoring the original PATH for the real binary
    so openrsync's local ``--server`` child does not re-enter the wrapper."""
    real = shutil.which("rsync")
    assert real is not None
    orig_path = os.environ["PATH"]
    wrapper = tmp_path / "bin" / "rsync"
    wrapper.parent.mkdir(exist_ok=True)
    wrapper.write_text(
        f"#!/bin/sh\n"
        f'PATH={shlex.quote(orig_path)} {shlex.quote(real)} "$@"\n'
        f"status=$?\n"
        f"{after}\n"
        f"exit $status\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrapper.parent}{os.pathsep}{orig_path}")


def _restored(target: Path) -> dict[str, str]:
    """The data files of a restored tree — the version manifest it keeps
    under `backup/` is tool state, like the one a recording writes."""
    return {path: sha for path, sha in _tree(target).items() if not path.startswith("backup/")}


class TestCreate:
    def test_every_file_hashed_and_tool_state_excluded(self, database):
        version = create_backup(database, log=None)
        assert version.number == 1
        manifest = version.manifest
        assert manifest["format"] == "stellarlib-backup/1"
        assert "stellarlib_version" in manifest["source"]
        paths = [f["path"] for f in manifest["files"]]
        assert paths == [
            "README.md",
            "bosz/r500/m+0.00/MANIFEST.json",
            "bosz/r500/m+0.00/duplicate.bin",
            "bosz/r500/m+0.00/spec1.txt",
            "bosz/r500/m+0.00/spec1.txt.gz",
            "database.json",
        ]
        for entry in manifest["files"]:
            assert entry["sha256"] == sha256_file(database / entry["path"])
            assert entry["size_bytes"] == (database / entry["path"]).stat().st_size
        assert manifest["totals"] == {
            "files": 6,
            "bytes": sum(f["size_bytes"] for f in manifest["files"]),
            "objects": 5,  # duplicate.bin shares spec1.txt.gz's bytes
        }
        assert set(manifest["excluded"]) == {
            "backup/",
            "export/",
            ".staging/",
            ".restore-cache/",
            "signature_cache.json",
            "/*.log",
            "/*.err",
            "/*.out",
        }
        assert sorted(s for s in manifest["skipped"] if s.endswith("(log)")) == [
            "build.err (log)",
            "build.log (log)",
            "fetch.out (log)",
        ]
        assert manifest["parent"] is None
        assert manifest["changes"] is None
        assert local_versions(database) == [1]
        assert read_local_manifest(database, 1)["version"] == 1

    def test_only_the_logs_of_the_root_stay_out(self, database):
        _write(database / "build-full.py", b"print('build')\n")
        _write(database / ".tls" / "ca-bundle.pem", b"-----BEGIN CERTIFICATE-----\n")
        product_log = database / "bosz" / "r500" / "m+0.00" / "history.log"
        _write(product_log, b"a file of the product, whatever its name\n")
        _write(database / "notes" / "run.log", b"a log below the root level\n")
        paths = [f["path"] for f in create_backup(database, log=None).manifest["files"]]
        assert {
            "build-full.py",
            ".tls/ca-bundle.pem",
            "bosz/r500/m+0.00/history.log",
        } <= set(paths)
        assert "notes/run.log" in paths
        assert not {p for p in paths if "/" not in p and p.endswith((".log", ".err", ".out"))}

    def test_only_the_root_signature_cache_stays_out(self, database):
        product_file = database / "bosz" / "r500" / "m+0.00" / SIGNATURE_CACHE_NAME
        nested_file = database / "notes" / SIGNATURE_CACHE_NAME
        _write(product_file, b'{"product": true}\n')
        _write(nested_file, b'{"nested": true}\n')
        manifest = create_backup(database, log=None).manifest
        paths = {f["path"] for f in manifest["files"]}
        assert SIGNATURE_CACHE_NAME not in paths
        assert "bosz/r500/m+0.00/signature_cache.json" in paths
        assert "notes/signature_cache.json" in paths
        assert [s for s in manifest["skipped"] if s.endswith("(cache)")] == [
            "signature_cache.json (cache)"
        ]

    def test_dry_run_writes_nothing(self, database):
        version = create_backup(database, dry_run=True, log=None)
        assert version.number == 1
        assert version.manifest_path is None
        assert not (database / "backup").exists()

    def test_second_version_counts_changes_against_the_first(self, database):
        create_backup(database, log=None)
        _write(database / "README.md", b"# changed\n")
        _write(database / "new.txt", b"new")
        (database / "database.json").unlink()
        version = create_backup(database, log=None)
        assert version.number == 2
        assert version.manifest["parent"] == 1
        changes = version.manifest["changes"]
        assert (
            changes["added"],
            changes["removed"],
            changes["modified"],
            changes["unchanged"],
        ) == (1, 1, 1, 4)
        assert changes["paths_added"] == ["new.txt"]
        assert changes["paths_removed"] == ["database.json"]
        assert changes["paths_modified"] == ["README.md"]
        assert changes["bytes_changed"] == 3 + 10

    def test_a_version_is_never_rewritten(self, database, monkeypatch):
        create_backup(database, log=None)
        before = (database / "backup" / "versions" / "v0000001" / "manifest.json").read_bytes()
        create_backup(database, log=None)
        assert local_versions(database) == [1, 2]
        assert (
            database / "backup" / "versions" / "v0000001" / "manifest.json"
        ).read_bytes() == before
        monkeypatch.setattr(
            "stellarlib.database.transfer.backup.latest_version", lambda _root: None
        )
        with pytest.raises(FileExistsError, match="never rewritten"):
            create_backup(database, log=None)


class TestHashingCache:
    @staticmethod
    def _count_reads(monkeypatch) -> list[Path]:
        reads: list[Path] = []
        real = sha256_file

        def counting(path, *args, **kwargs):
            reads.append(Path(path))
            return real(path, *args, **kwargs)

        monkeypatch.setattr("stellarlib.database.signature_cache.sha256_file", counting)
        monkeypatch.setattr("stellarlib.database.transfer.backup.sha256_file", counting)
        return reads

    def test_an_unchanged_file_is_served_and_a_changed_one_is_read(self, database, monkeypatch):
        reads = self._count_reads(monkeypatch)
        create_backup(database, log=None)
        assert len(reads) == 6
        assert (database / SIGNATURE_CACHE_NAME).is_file()
        reads.clear()
        create_backup(database, log=None)
        assert reads == []
        # pin mtime explicitly: two rapid writes can share one coarse mtime tick
        path = database / "README.md"
        path.write_bytes(b"X" * path.stat().st_size)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        third = create_backup(database, log=None)
        assert reads == [path]
        assert third.manifest["changes"]["paths_modified"] == ["README.md"]
        assert third.manifest["changes"]["modified"] == 1

    def test_no_cache_reads_every_file_and_says_so(self, database, monkeypatch):
        reads = self._count_reads(monkeypatch)
        create_backup(database, log=None)
        reads.clear()
        lines: list[str] = []
        create_backup(database, cache=False, log=lines.append)
        assert len(reads) == 6
        assert "by reading every file" in "\n".join(lines)

    def test_both_modes_record_the_same_manifest(self, database):
        cached = create_backup(database, log=None).manifest
        lines: list[str] = []
        full = create_backup(database, cache=False, log=lines.append).manifest
        assert "by reading every file" in "\n".join(lines)
        assert cached["files"] == full["files"]
        assert full["changes"]["unchanged"] == 6
        volatile = {"version", "created_at", "parent", "changes"}
        assert {k: v for k, v in cached.items() if k not in volatile} == {
            k: v for k, v in full.items() if k not in volatile
        }

    def test_a_dry_run_touches_no_cache_file(self, tmp_path):
        root = tmp_path / "db"
        _write(root / "README.md", b"# a database\n")
        create_backup(root, dry_run=True, log=None)
        assert not (root / SIGNATURE_CACHE_NAME).exists()
        assert not (root / "backup").exists()

    def test_a_callers_cache_instance_is_used_but_never_saved_by_create(
        self, database, monkeypatch
    ):
        cache = SignatureCache(database, writable=False)
        create_backup(database, cache=cache, log=None)
        reads = self._count_reads(monkeypatch)
        create_backup(database, cache=cache, log=None)
        assert reads == []
        assert (database / SIGNATURE_CACHE_NAME).read_bytes() == b"{}\n"


class TestObjects:
    def test_staging_hard_links_the_database_files(self, database, tmp_path):
        version = create_backup(database, log=None)
        staging = tmp_path / "staging"
        _stage_objects(database, version.manifest, staging, log=lambda _: None)
        by_sha: dict[str, dict] = {}
        for entry in version.manifest["files"]:
            by_sha.setdefault(entry["sha256"], entry)
        for sha, entry in by_sha.items():
            staged = staging / _object_path(sha)
            assert staged.stat().st_ino == (database / entry["path"]).stat().st_ino
            assert staged.stat().st_nlink == 2
            assert sha256_file(staged) == sha
        assert len([p for p in (staging / "objects").rglob("*") if p.is_file()]) == 5


class TestPushAndVerify:
    def test_push_stores_each_object_once_and_every_manifest(self, database, repository):
        create_backup(database, log=None)
        _write(database / "new.txt", b"new")
        second = create_backup(database, log=None)
        report = push_backup(database, repository, version=second.number, log=None)
        assert (report.version, report.objects_sent, report.unrestorable) == (2, 6, [])
        repo = Path(repository)
        objects = [p for p in (repo / "objects").rglob("*") if p.is_file()]
        assert len(objects) == 6
        for obj in objects:
            assert obj.name == sha256_file(obj)
        assert sorted(p.name for p in (repo / "versions").iterdir()) == ["v0000001", "v0000002"]
        assert not (database / "backup" / ".staging").exists()

    def test_verify_reports_missing_and_truncated_objects(self, database, repository):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        report = verify_backup(database, repository, log=None)
        assert report.ok
        assert report.objects == 5
        first, second = (f["sha256"] for f in version.manifest["files"][:2])
        Path(repository, _object_path(first)).unlink()
        short = Path(repository, _object_path(second))
        short.write_bytes(short.read_bytes()[:-1])
        report = verify_backup(database, repository, log=None)
        assert not report.ok
        assert report.missing == [f"{first[:2]}/{first}"]
        assert report.size_mismatches == [f"{second[:2]}/{second}"]

    def test_verify_by_checksum_reports_a_same_size_corruption(self, database, repository):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        sha = version.manifest["files"][1]["sha256"]
        obj = Path(repository) / _object_path(sha)
        data = obj.read_bytes()
        obj.write_bytes(bytes([data[0] ^ 0xFF]) + data[1:])
        assert verify_backup(database, repository, log=None).ok
        report = verify_backup(database, repository, checksum=True, log=None)
        assert report.by_checksum
        assert not report.ok
        assert report.checksum_mismatches == [f"{sha[:2]}/{sha}"]
        assert report.changed_locally == []
        assert "1 checksum mismatches" in report.summary()

    def test_verify_by_checksum_does_not_charge_a_locally_rewritten_file_to_the_repository(
        self, database, repository
    ):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        assert verify_backup(database, repository, checksum=True, log=None).ok
        path = database / "README.md"
        path.write_bytes(b"X" * path.stat().st_size)
        report = verify_backup(database, repository, checksum=True, log=None)
        assert not report.ok
        assert report.checksum_mismatches == []
        assert report.changed_locally == ["README.md"]
        assert "1 not judgeable" in report.summary()
        assert verify_backup(database, repository, log=None).ok

    def test_verify_does_not_charge_a_locally_resized_file_to_the_repository(
        self, database, repository
    ):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        path = database / "README.md"
        path.write_bytes(b"# a database, with a line added since the version\n")
        for checksum in (False, True):
            report = verify_backup(database, repository, checksum=checksum, log=None)
            assert not report.ok
            assert report.size_mismatches == []
            assert report.checksum_mismatches == []
            assert report.changed_locally == ["README.md"]
            assert "0 size mismatches" in report.summary()
            assert "1 not judgeable" in report.summary()

    def test_verify_still_charges_a_repository_object_of_another_size_to_the_repository(
        self, database, repository
    ):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        short, extended = (f["sha256"] for f in version.manifest["files"][:2])
        truncated_obj = Path(repository) / _object_path(short)
        truncated_obj.write_bytes(truncated_obj.read_bytes()[:-1])
        extended_obj = Path(repository) / _object_path(extended)
        extended_obj.write_bytes(extended_obj.read_bytes() + b"x")
        for checksum in (False, True):
            report = verify_backup(database, repository, checksum=checksum, log=None)
            assert not report.ok
            assert set(report.size_mismatches) == {
                f"{short[:2]}/{short}",
                f"{extended[:2]}/{extended}",
            }
            assert report.checksum_mismatches == []
            assert report.changed_locally == []
            assert "2 size mismatches" in report.summary()

    def test_verify_judges_the_two_sides_each_on_its_own(self, database, repository):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        (database / "README.md").write_bytes(b"# a database, with a line added since the version\n")
        sha = version.manifest["files"][1]["sha256"]
        truncated_obj = Path(repository) / _object_path(sha)
        truncated_obj.write_bytes(truncated_obj.read_bytes()[:-1])
        for checksum in (False, True):
            report = verify_backup(database, repository, checksum=checksum, log=None)
            assert not report.ok
            assert report.changed_locally == ["README.md"]
            assert report.size_mismatches == [f"{sha[:2]}/{sha}"]
            assert report.checksum_mismatches == []

    def test_push_refuses_a_version_whose_file_changed_since(self, database, repository):
        create_backup(database, log=None)
        path = database / "README.md"
        path.write_bytes(b"X" * path.stat().st_size)
        with pytest.raises(DataIntegrityError, match=r"README\.md"):
            push_backup(database, repository, log=None)
        assert not (Path(repository) / "objects").exists()
        assert remote_versions(repository, log=None) == []
        assert not (database / "backup" / ".staging").exists()

    def test_push_refuses_a_version_whose_file_was_removed_since(self, database, repository):
        create_backup(database, log=None)
        (database / "README.md").unlink()
        with pytest.raises(DataIntegrityError, match=r"README\.md.*removed|removed.*README"):
            push_backup(database, repository, log=None)
        assert not (Path(repository) / "objects").exists()
        report = verify_backup(database, repository, log=None)
        assert not report.ok
        assert report.changed_locally == ["README.md"]

    def test_a_later_push_publishes_an_earlier_version_whose_bytes_came_back(
        self, database, repository, tmp_path
    ):
        content = (database / "README.md").read_bytes()
        create_backup(database, log=None)
        expected = _backed_up(database)
        (database / "README.md").unlink()
        create_backup(database, log=None)
        _write(database / "notes" / "readme-copy", content)
        create_backup(database, log=None)
        report = push_backup(database, repository, log=None)
        assert report.unrestorable == []
        assert remote_versions(repository, log=None) == [1, 2, 3]
        target = tmp_path / "restored-v1"
        restore_backup(repository, target, version=1, log=None)
        assert _restored(target) == expected

    def test_push_repairs_a_truncated_object(self, database, repository):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        obj = Path(repository) / _object_path(version.manifest["files"][2]["sha256"])
        full = obj.read_bytes()
        obj.write_bytes(full[:-5])
        push_backup(database, repository, log=None)
        assert obj.read_bytes() == full
        assert verify_backup(database, repository, log=None).ok

    def test_remote_versions_and_listing(self, database, repository):
        create_backup(database, log=None)
        create_backup(database, destination=repository, log=None)
        assert remote_versions(repository, log=None) == []
        push_backup(database, repository, log=None)
        assert remote_versions(repository, log=None) == [1, 2]
        text = list_backups(database, repository, log=None)
        assert "2 version(s) kept locally" in text
        assert "version 1" in text
        assert "version 2" in text

    def test_an_unreachable_repository_is_an_error(self, tmp_path):
        with pytest.raises(NotADirectoryError, match="not reachable"):
            remote_versions(f"{tmp_path / 'missing'}/", log=None)

    def test_a_failed_listing_is_not_read_as_no_versions(self, repository, monkeypatch):
        real_run = subprocess.run

        def run(command, **kwargs):
            if any("versions/" in part for part in command):
                return subprocess.CompletedProcess(command, 255, "", "ssh: connection closed")
            return real_run(command, **kwargs)

        monkeypatch.setattr("stellarlib.database.transfer.backup.subprocess.run", run)
        with pytest.raises(RsyncError, match=r"rsync could not list .* \(exit 255\)"):
            remote_versions(repository, log=None)

    def test_a_failed_rsync_names_its_reason_as_rsync_error(
        self, repository, tmp_path, monkeypatch
    ):
        assert issubclass(RsyncError, StellarLibError)
        _failing_rsync(tmp_path, monkeypatch, _DISK_FULL)
        with pytest.raises(RsyncError, match="No space left on device") as caught:
            remote_manifests(repository, [1], log=None)
        assert str(caught.value) == f"rsync failed (23): {_DISK_FULL}"
        assert isinstance(caught.value.__cause__, subprocess.CalledProcessError)

    def test_a_failed_push_rsync_is_an_rsync_error(
        self, database, repository, tmp_path, monkeypatch
    ):
        """The push runs with live progress and captures nothing; its
        failure still surfaces as RsyncError, naming the exit status."""
        create_backup(database, log=None)
        _failing_rsync(tmp_path, monkeypatch, _DISK_FULL, when="--progress")
        with pytest.raises(RsyncError) as caught:
            push_backup(database, repository, log=None)
        assert str(caught.value) == "rsync failed (23)"
        assert isinstance(caught.value.__cause__, subprocess.CalledProcessError)
        assert remote_versions(repository, log=None) == []

    def test_push_never_rewrites_another_databases_manifest(self, database, repository, tmp_path):
        create_backup(database, destination=repository, log=None)
        push_backup(database, repository, log=None)
        other = tmp_path / "other"
        shutil.copytree(database, other, ignore=shutil.ignore_patterns("backup"))
        create_backup(other, log=None)
        with pytest.raises(FileExistsError, match="another database's"):
            push_backup(other, repository, log=None)
        assert remote_manifests(repository, [1], log=None)[1] == read_local_manifest(database, 1)
        assert create_backup(other, destination=repository, log=None).number == 2
        report = push_backup(other, repository, log=None)
        assert (report.version, report.unrestorable) == (2, [1])
        assert remote_versions(repository, log=None) == [1, 2]
        assert remote_manifests(repository, [1], log=None)[1] == read_local_manifest(database, 1)


class TestProgress:
    def test_a_loop_reports_when_the_interval_has_elapsed_not_every_step(self):
        now = [0.0]
        lines: list[str] = []
        progress = Progress(
            lines.append, "verified", "objects", total=10, total_bytes=100, clock=lambda: now[0]
        )
        for _ in range(4):
            progress.step(10)
        assert lines == []
        now[0] = 20.0
        progress.step(10)
        assert lines == []
        now[0] = 30.0
        progress.step(10)
        assert lines == ["verified 6 of 10 objects (60 of 100 bytes) in 30 s"]
        now[0] = 45.0
        progress.step(10)
        progress.step(10)
        assert len(lines) == 1
        now[0] = 59.9
        progress.step(10)
        assert len(lines) == 1
        now[0] = 60.0
        progress.step(10)
        assert lines[-1] == "verified 10 of 10 objects (100 of 100 bytes) in 60 s"

    def test_create_reports_start_beats_and_end(self, database, monkeypatch):
        monkeypatch.setattr("stellarlib.progress.PROGRESS_EVERY", 0.0)
        lines: list[str] = []
        version = create_backup(database, cache=False, log=lines.append)
        n_files = version.manifest["totals"]["files"]
        total_bytes = version.manifest["totals"]["bytes"]
        assert lines[0] == (
            f"hashing {n_files} files, {total_bytes:,} bytes, under {database} "
            "(by reading every file)"
        )
        beats = [ln for ln in lines if ln.startswith("hashed ") and " of " in ln]
        assert len(beats) == n_files
        assert re.fullmatch(
            rf"hashed {n_files} of {n_files} files \({total_bytes:,} of {total_bytes:,} bytes\) in \d+ s",
            beats[-1],
        )
        assert re.search(
            rf"^hashed {n_files} files, {total_bytes:,} bytes, under .* in \d+ s$",
            lines[-2],
        )

    def test_push_reports_pre_send_check_and_transfer_phases(
        self, database, repository, monkeypatch
    ):
        version = create_backup(database, log=None)
        n_objects = version.manifest["totals"]["objects"]
        monkeypatch.setattr("stellarlib.progress.PROGRESS_EVERY", 0.0)
        lines: list[str] = []
        push_backup(database, repository, log=lines.append)
        assert any(ln.startswith(f"checking {n_objects} object(s) to send (") for ln in lines)
        check_beats = [ln for ln in lines if ln.startswith("checked ") and " of " in ln]
        assert len(check_beats) == n_objects
        assert any(
            re.fullmatch(
                rf"checked {n_objects} object\(s\) to send against their sha256 in \d+ s", ln
            )
            for ln in lines
        )
        assert any(ln.startswith(f"pushing {n_objects} object(s), ") for ln in lines)
        assert any(re.fullmatch(r"push finished in \d+ s", ln) for ln in lines)

    def test_verify_reports_phases_for_size_and_checksum(self, database, repository):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        for checksum, mode in ((False, "size"), (True, "checksum")):
            lines: list[str] = []
            report = verify_backup(database, repository, checksum=checksum, log=lines.append)
            assert report.ok
            assert any(
                re.fullmatch(rf"verifying 5 objects \([\d,]+ bytes\) by {mode}", ln) for ln in lines
            )
            assert any(re.fullmatch(rf"verified 5 objects by {mode} in \d+ s", ln) for ln in lines)

    def test_verify_stream_counts_itemize_objects_and_emits_silent_heartbeat(self, monkeypatch):
        sha_a = "a" * 64
        sha_b = "b" * 64
        size_of = {sha_a: 100, sha_b: 250}
        monkeypatch.setattr("stellarlib.progress.PROGRESS_EVERY", 0.0)
        lines: list[str] = []
        emit_script = (
            f"print('.d          ./'); "
            f"print('.f          aa/{sha_a}'); "
            f"print('<fc........ bb/{sha_b}')"
        )
        mismatches = _run_verify_rsync(
            [sys.executable, "-c", emit_script],
            size_of=size_of,
            checksum=True,
            log=lines.append,
        )
        assert mismatches == [f"<fc........ bb/{sha_b}"]
        beats = [ln for ln in lines if ln.startswith("verified ") and " of " in ln]
        assert len(beats) == 2
        assert beats[0].startswith("verified 1 of 2 objects (100 of 350 bytes)")
        assert beats[1].startswith("verified 2 of 2 objects (350 of 350 bytes)")

        monkeypatch.setattr("stellarlib.progress.PROGRESS_EVERY", 0.05)
        silent_lines: list[str] = []
        mismatches = _run_verify_rsync(
            [sys.executable, "-c", "import time; time.sleep(0.18)"],
            size_of=size_of,
            checksum=True,
            log=silent_lines.append,
        )
        assert mismatches == []
        heartbeats = [ln for ln in silent_lines if "elapsed" in ln]
        assert heartbeats
        assert heartbeats[0].startswith("verifying 2 objects by checksum, ")


class TestRestore:
    def test_rebuilds_the_tree_without_any_local_state(self, database, repository, tmp_path):
        create_backup(database, log=None)
        _write(database / "bosz" / "r500" / "m+0.00" / "spec2.txt.gz", b"second spectrum")
        second = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        expected = _backed_up(database)
        shutil.rmtree(database / "backup")
        target = tmp_path / "restored"
        report = restore_backup(repository, target, version=second.number, log=None)
        assert report.files == 7
        assert report.moved == 6
        assert report.copied == 1
        assert _restored(target) == expected
        assert not (target / ".restore-cache").exists()

    def test_every_version_restores_after_the_whole_database_is_gone(
        self, database, repository, tmp_path
    ):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        first = _backed_up(database)
        _write(database / "bosz" / "r500" / "m+0.00" / "spec2.txt.gz", b"second spectrum")
        (database / "README.md").unlink()
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        second = _backed_up(database)
        shutil.rmtree(database)

        assert "2 version(s)" in list_backups(None, repository, log=None)
        for number, expected in ((1, first), (2, second)):
            target = tmp_path / f"restored-{number}"
            report = restore_backup(repository, target, version=number, log=None)
            assert report.files == len(expected)
            assert _restored(target) == expected
            assert local_versions(target) == [number]
            assert (
                read_local_manifest(target, number)
                == remote_manifests(repository, [number], log=None)[number]
            )
            assert verify_backup(target, repository, log=None).ok
        newest = tmp_path / "newest"
        restore_backup(repository, newest, log=None)
        assert _restored(newest) == second
        assert local_versions(newest) == [2]

    def test_a_push_never_publishes_a_version_it_cannot_restore(self, database, repository):
        create_backup(database, log=None)
        (database / "README.md").unlink()
        create_backup(database, log=None)
        expected = _backed_up(database)
        lines: list[str] = []
        report = push_backup(database, repository, log=lines.append)
        assert report.unrestorable == [1]
        assert any("NOTICE version 1 is kept locally" in ln for ln in lines)
        assert any("was not sent" in ln for ln in lines)
        assert remote_versions(repository, log=None) == [2]
        assert local_versions(database) == [1, 2]
        assert remote_manifests(repository, [], log=None) == {}
        with pytest.raises(FileNotFoundError, match=r"holds no version 1"):
            restore_backup(repository, Path(repository) / "nowhere-version-1", version=1, log=None)
        shutil.rmtree(database)
        restored = Path(repository).parent / "restored"
        restore_backup(repository, restored, log=None)
        assert _restored(restored) == expected

    def test_restores_the_newest_version_by_default_and_refuses_a_non_empty_target(
        self, database, repository, tmp_path
    ):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        target = tmp_path / "restored"
        restore_backup(repository, target, log=None)
        with pytest.raises(FileExistsError, match="never overwrites"):
            restore_backup(repository, target, log=None)

    def test_keeps_the_cache_when_asked(self, database, repository, tmp_path):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        target = tmp_path / "restored"
        report = restore_backup(repository, target, keep_cache=True, log=None)
        assert report.moved == 0
        assert report.copied == 6
        cache = target / ".restore-cache"
        assert len([p for p in (cache / "objects").rglob("*") if p.is_file()]) == 5
        version = create_backup(target, log=None)
        assert ".restore-cache/" in version.manifest["excluded"]
        assert all(not f["path"].startswith(".restore-cache") for f in version.manifest["files"])

    def test_a_corrupt_object_stops_the_restore_before_anything_lands(
        self, database, repository, tmp_path
    ):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        sha = version.manifest["files"][0]["sha256"]
        obj = Path(repository) / _object_path(sha)
        obj.write_bytes(bytes(1) * obj.stat().st_size)
        target = tmp_path / "restored"
        with pytest.raises(DataIntegrityError, match="fail their sha256"):
            restore_backup(repository, target, log=None)
        assert not target.exists()
        assert not (tmp_path / ".restored.restoring").exists()
        empty = tmp_path / "empty-repo"
        empty.mkdir()
        with pytest.raises(FileNotFoundError, match="holds no version"):
            restore_backup(f"{empty}/", tmp_path / "elsewhere", log=None)

    def test_reports_each_phase(self, database, repository, tmp_path):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        files = version.manifest["files"]
        objects = {f["sha256"]: f["size_bytes"] for f in files}
        tree_bytes = sum(f["size_bytes"] for f in files)
        lines: list[str] = []
        target = tmp_path / "restored"
        restore_backup(repository, target, log=lines.append)
        commands = [line for line in lines if line.startswith("rsync ")]
        assert ["--progress" in command.split() for command in commands] == [False, True]
        phases = [re.sub(r"in \d+ s$", "in N s", line) for line in lines if line not in commands]
        assert phases == [
            f"pulling {len(objects)} objects, {sum(objects.values()):,} bytes",
            "pull finished in N s",
            f"verifying {len(objects)} objects against their sha256",
            f"verified {len(objects)} objects in N s",
            f"placing {len(files)} files",
            f"placed {len(files)} files in N s",
            f"restored version 1 to {target}: {len(files)} files, {tree_bytes:,} bytes "
            f"({len(objects)} objects moved into place, 1 copied)",
        ]

    def test_a_long_loop_says_how_far_it_has_got(self, database, repository, tmp_path, monkeypatch):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        files = version.manifest["files"]
        objects = {f["sha256"]: f["size_bytes"] for f in files}
        monkeypatch.setattr("stellarlib.progress.PROGRESS_EVERY", 0.0)
        lines: list[str] = []
        restore_backup(repository, tmp_path / "restored", log=lines.append)
        beats = [line for line in lines if " of " in line]
        assert [re.sub(r" \(.*", "", line) for line in beats] == [
            *(f"verified {n} of {len(objects)} objects" for n in range(1, len(objects) + 1)),
            *(f"placed {n} of {len(files)} files" for n in range(1, len(files) + 1)),
        ]
        assert re.fullmatch(
            rf"verified {len(objects)} of {len(objects)} objects "
            rf"\({sum(objects.values()):,} of {sum(objects.values()):,} bytes\) in \d+ s",
            beats[len(objects) - 1],
        )
        assert re.fullmatch(
            rf"placed {len(files)} of {len(files)} files "
            rf"\({sum(f['size_bytes'] for f in files):,} of "
            rf"{sum(f['size_bytes'] for f in files):,} bytes\) in \d+ s",
            beats[-1],
        )

    def test_sweeps_the_staging_of_an_interrupted_restore(self, database, repository, tmp_path):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        target = tmp_path / "restored"
        (tmp_path / ".restored.restoring" / "bosz").mkdir(parents=True)
        restore_backup(repository, target, log=None)
        assert _restored(target) == _backed_up(database)

    def test_a_manifest_naming_a_path_outside_the_tree_is_refused(
        self, database, repository, tmp_path
    ):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        manifest_path = Path(repository) / "versions" / "v0000001" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][0]["path"] = "../escape.md"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        target = tmp_path / "restored"
        with pytest.raises(DataIntegrityError, match="malformed manifest entry"):
            restore_backup(repository, target, log=None)
        assert not (tmp_path / "escape.md").exists()
        assert not target.exists()
        assert not (tmp_path / ".restored.restoring").exists()


class TestRemoteProtocol:
    def test_the_whole_flow_over_the_remote_protocol(self, database, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()
        shell = tmp_path / "fakersh"
        shell.write_text('#!/bin/sh\nshift\nexec "$@"\n', encoding="utf-8")
        shell.chmod(0o755)
        monkeypatch.setenv("RSYNC_RSH", str(shell))
        destination = f"othermachine:{repo}/"
        create_backup(database, destination=destination, log=None)
        push_backup(database, destination, log=None)
        report = verify_backup(database, destination, log=None)
        assert report.ok
        assert report.objects == 5
        assert _object_count(repo) == 5
        # remote itemized lines use "<f...": inject missing and truncated objects on far side
        objects = sorted(p for p in (repo / "objects").rglob("*") if p.is_file())
        objects[0].unlink()
        objects[1].write_bytes(objects[1].read_bytes()[:-1])
        report = verify_backup(database, destination, log=None)
        assert not report.ok
        assert report.missing == [objects[0].relative_to(repo / "objects").as_posix()]
        assert report.size_mismatches == [objects[1].relative_to(repo / "objects").as_posix()]
        pushed = push_backup(database, destination, log=None)
        assert pushed.objects_sent == 2
        assert pushed.unrestorable == []
        assert verify_backup(database, destination, log=None).ok
        assert verify_backup(database, destination, checksum=True, log=None).ok
        target = tmp_path / "restored"
        restore_backup(destination, target, log=None)
        assert _restored(target) == _backed_up(database)
        assert "1 version(s)" in list_backups(None, destination, log=None)


class TestLogOffAndDefaultStream:
    def test_no_line_at_all_from_any_entry_point(self, database, repository, tmp_path, capfd):
        version = create_backup(database, log=None)
        assert version.number == 1
        report = push_backup(database, repository, log=None)
        assert (report.version, report.objects_sent, report.unrestorable) == (1, 5, [])
        for checksum in (False, True):
            assert verify_backup(database, repository, checksum=checksum, log=None).ok
        assert restore_backup(repository, tmp_path / "restored", log=None).files == 6
        assert _restored(tmp_path / "restored") == _backed_up(database)
        assert "version 1" in list_backups(database, repository, log=None)
        assert remote_versions(repository, log=None) == [1]
        assert remote_manifests(repository, [1], log=None)[1]["version"] == 1
        captured = capfd.readouterr()
        assert (captured.out, captured.err) == ("", "")

    def test_the_findings_do_not_depend_on_the_log(self, database, repository):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        first = read_local_manifest(database, 1)["files"][0]["sha256"]
        Path(repository, _object_path(first)).unlink()
        quiet = verify_backup(database, repository, log=None)
        lines: list[str] = []
        loud = verify_backup(database, repository, log=lines.append)
        assert (quiet.ok, quiet.missing) == (loud.ok, loud.missing)
        assert quiet.missing == [f"{first[:2]}/{first}"]
        assert lines

    def test_only_none_silences_rsyncs_own_progress(self, database, repository, capfd):
        create_backup(database, log=lambda _: None)
        push_backup(database, repository, log=lambda _: None)
        assert capfd.readouterr().out
        _write(database / "new.txt", b"new")
        create_backup(database, log=lambda _: None)
        push_backup(database, repository, log=None)
        captured = capfd.readouterr()
        assert (captured.out, captured.err) == ("", "")

    def test_default_log_reports_to_stderr_including_rsync(
        self, database, repository, tmp_path, capfd
    ):
        create_backup(database)
        push_backup(database, repository)
        verify_backup(database, repository)
        restore_backup(repository, tmp_path / "restored")
        captured = capfd.readouterr()
        assert captured.out == ""
        assert "pushed version 1" in captured.err
        assert "restored version 1" in captured.err


class TestTool:
    def test_the_whole_flow_over_the_remote_protocol_via_cli(self, database, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()
        shell = tmp_path / "fakersh"
        shell.write_text('#!/bin/sh\nshift\nexec "$@"\n', encoding="utf-8")
        shell.chmod(0o755)
        monkeypatch.setenv("RSYNC_RSH", str(shell))
        destination = f"othermachine:{repo}/"
        assert main(["backup", str(database), "--destination", destination]) == 0
        assert verify_backup(database, destination, log=None).ok
        objects = sorted(p for p in (repo / "objects").rglob("*") if p.is_file())
        objects[0].unlink()
        objects[1].write_bytes(objects[1].read_bytes()[:-1])
        assert main(["verify", str(database), "--destination", destination]) == 1
        assert main(["push", str(database), "--destination", destination]) == 0
        assert main(["verify", "--checksum", str(database), "--destination", destination]) == 0
        target = tmp_path / "restored"
        assert main(["restore", "--destination", destination, "--target", str(target)]) == 0
        assert _restored(target) == _backed_up(database)
        assert main(["list", "--destination", destination]) == 0

    def test_create_consults_the_destination_but_never_pushes(self, database, repository, capsys):
        assert main(["create", str(database), "--destination", repository]) == 0
        assert "version 1" in capsys.readouterr().out
        assert remote_versions(repository, log=None) == []
        assert not (Path(repository) / "objects").exists()
        assert main(["create", str(database), "--destination", repository, "--no-cache"]) == 0
        assert remote_versions(repository, log=None) == []

    def test_backup_verify_restore_through_the_cli(self, database, repository, tmp_path, capsys):
        assert main(["backup", str(database), "--destination", repository]) == 0
        assert main(["verify", str(database), "--destination", repository]) == 0
        target = tmp_path / "restored"
        assert main(["restore", "--destination", repository, "--target", str(target)]) == 0
        assert _restored(target) == _backed_up(database)
        assert "restored version 1" in capsys.readouterr().err
        assert main(["list", str(database), "--destination", repository]) == 0
        assert "1 version(s)" in capsys.readouterr().out

    def test_unrestorable_version_exits_one_with_notice_on_stderr(
        self, database, repository, capsys
    ):
        create_backup(database, log=None)
        (database / "README.md").unlink()
        create_backup(database, log=None)
        assert main(["push", str(database), "--destination", repository]) == 1
        captured = capsys.readouterr()
        assert "NOTICE version 1 is kept locally" in captured.err
        assert "was not sent" in captured.err

    def test_the_cli_reports_the_reason_a_failing_rsync_gave(
        self, database, repository, tmp_path, capsys, monkeypatch
    ):
        _failing_rsync(tmp_path, monkeypatch, _DISK_FULL, when="manifests.txt")
        create_backup(database, log=None)
        assert main(["push", str(database), "--destination", repository]) == 2
        lines = capsys.readouterr().err.splitlines()
        assert lines[-1] == f"error: rsync failed (23): {_DISK_FULL}"
        assert _object_count(repository) == 5
        assert remote_versions(repository, log=None) == []

    def test_only_an_rsync_failure_is_printed_as_an_error_line(
        self, database, repository, tmp_path, monkeypatch, capsys
    ):
        _failing_rsync(tmp_path, monkeypatch, _DISK_FULL, when="manifests.txt")
        create_backup(database, log=None)
        assert main(["push", str(database), "--destination", repository]) == 2
        lines = capsys.readouterr().err.splitlines()
        assert lines[-1] == f"error: rsync failed (23): {_DISK_FULL}"

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr("tools.database.db_backup.push_backup", boom)
        with pytest.raises(RuntimeError, match="boom"):
            main(["push", str(database), "--destination", repository])

    def test_the_log_keeps_its_place_beside_rsyncs_output_in_a_redirect(
        self, database, repository, tmp_path, monkeypatch
    ):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        _wrap_rsync(tmp_path, monkeypatch, 'echo "rsync has run"')
        script = Path(main.__code__.co_filename)
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                "restore",
                "--destination",
                repository,
                "--target",
                str(tmp_path / "restored"),
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        lines = [line for line in result.stderr.replace("\r", "\n").splitlines() if line.strip()]
        tags = {"pulling ": "pulling", "pull finished": "pull done", "rsync has run": "rsync"}
        marks = [tag for line in lines for prefix, tag in tags.items() if line.startswith(prefix)]
        assert marks == ["pulling", "rsync", "pull done"]
        assert _restored(tmp_path / "restored") == _backed_up(database)

    def test_backup_command_flushes_summary_before_push_rsync_in_a_redirect(
        self, database, repository, tmp_path, monkeypatch
    ):
        _wrap_rsync(
            tmp_path,
            monkeypatch,
            'case " $* " in *" --progress "*) echo "push rsync ran" ;; esac',
        )
        script = Path(main.__code__.co_filename)
        result = subprocess.run(
            [sys.executable, str(script), "backup", str(database), "--destination", repository],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert result.returncode == 0, result.stdout
        lines = [line for line in result.stdout.replace("\r", "\n").splitlines() if line.strip()]
        tags = {
            "version 1 of ": "summary",
            "pushing ": "pushing",
            "push rsync ran": "rsync",
            "push finished": "push done",
        }
        marks = [tag for line in lines for prefix, tag in tags.items() if line.startswith(prefix)]
        assert marks == ["summary", "pushing", "rsync", "push done"]

    def test_a_push_failing_under_live_progress_exits_two(
        self, database, repository, tmp_path, monkeypatch, capfd
    ):
        create_backup(database, log=None)
        _failing_rsync(tmp_path, monkeypatch, _DISK_FULL, when="--progress")
        assert main(["push", str(database), "--destination", repository]) == 2
        captured = capfd.readouterr()
        assert captured.out == ""
        assert _DISK_FULL in captured.err  # rsync's own stderr, inherited
        assert captured.err.splitlines()[-1] == "error: rsync failed (23)"
        assert remote_versions(repository, log=None) == []

    def test_list_without_a_database_or_a_destination_is_a_usage_error(self, capsys):
        assert main(["list"]) == 2
        captured = capsys.readouterr()
        assert (captured.out, captured.err) == (
            "",
            "error: give a database and/or --destination\n",
        )

    def test_push_of_an_unrecorded_version_exits_two(self, database, repository, capsys):
        assert main(["push", str(database), "--destination", repository]) == 2
        captured = capsys.readouterr()
        assert (captured.out, captured.err) == (
            "",
            f"error: {database} keeps no backup version; create one first\n",
        )
        assert not (Path(repository) / "objects").exists()


class TestStreams:
    def test_create_states_the_version_on_stdout_and_reports_on_stderr(self, database, capfd):
        assert main(["create", str(database)]) == 0
        captured = capfd.readouterr()
        assert re.fullmatch(r"version 1 of .+\n", captured.out)
        assert any(line.startswith("hashing ") for line in captured.err.splitlines())
        manifest = database / "backup" / "versions" / "v0000001" / "manifest.json"
        assert f"wrote {manifest}" in captured.err

    def test_push_reports_on_stderr_with_rsyncs_own_output(
        self, database, repository, tmp_path, monkeypatch, capfd
    ):
        create_backup(database, log=None)
        _wrap_rsync(tmp_path, monkeypatch, 'echo "rsync has run"')
        assert main(["push", str(database), "--destination", repository]) == 0
        captured = capfd.readouterr()
        assert captured.out == ""
        assert "pushing 5 object(s)" in captured.err
        assert "rsync has run" in captured.err
        assert "pushed version 1 (5 object(s) sent)" in captured.err

    def test_list_prints_the_listing_on_stdout_alone(self, database, repository, capfd):
        create_backup(database, log=None)
        assert main(["list", str(database), "--destination", repository]) == 0
        captured = capfd.readouterr()
        assert captured.out.startswith(f"{database}: 1 version(s) kept locally\n")
        assert captured.err == ""

    def test_verify_states_its_findings_on_stdout_and_reports_on_stderr(
        self, database, repository, capfd
    ):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        assert main(["verify", str(database), "--destination", repository]) == 0
        captured = capfd.readouterr()
        assert captured.out == ""
        assert ": OK — " in captured.err
        first = read_local_manifest(database, 1)["files"][0]["sha256"]
        Path(repository, _object_path(first)).unlink()
        assert main(["verify", str(database), "--destination", repository]) == 1
        captured = capfd.readouterr()
        assert captured.out == f"  missing: {first[:2]}/{first}\n"
        assert ": FAILED — " in captured.err

    def test_restore_reports_on_stderr(self, database, repository, tmp_path, capfd):
        create_backup(database, log=None)
        push_backup(database, repository, log=None)
        target = tmp_path / "restored"
        assert main(["restore", "--destination", repository, "--target", str(target)]) == 0
        captured = capfd.readouterr()
        assert captured.out == ""
        assert "restored version 1" in captured.err

    def test_quiet_reports_nothing_and_states_each_outcome_on_stdout(
        self, database, repository, tmp_path, monkeypatch, capfd
    ):
        _wrap_rsync(tmp_path, monkeypatch, 'echo "rsync has run"')
        target = tmp_path / "restored"
        commands = [
            ["create", str(database), "--quiet"],
            ["backup", str(database), "--destination", repository, "--quiet"],
            ["verify", str(database), "--destination", repository, "--quiet"],
            ["restore", "--destination", repository, "--target", str(target), "--quiet"],
            ["list", str(database), "--destination", repository, "--quiet"],
            ["push", str(database), "--destination", repository, "--quiet"],
        ]
        for command in commands:
            assert main(command) == 0, command
        captured = capfd.readouterr()
        assert captured.err == ""
        assert "rsync has run" not in captured.out
        out = captured.out.splitlines()
        assert out[0].startswith("version 1 of ")
        assert out[1].startswith("version 2 of ")
        assert out[2] == "pushed version 2 (5 object(s) sent)"
        assert out[3].startswith(f"verify version 2 against {repository}: OK — ")
        assert out[4].startswith("restored version 2 to ")
        assert out[5].startswith(f"{database}: 2 version(s) kept locally")
        assert out[-1] == "pushed version 2 (0 object(s) sent)"
        assert _restored(target) == _backed_up(database)
        missing = f"{tmp_path / 'missing'}/"
        assert main(["verify", str(database), "--destination", missing, "--quiet"]) == 2
        captured = capfd.readouterr()
        assert captured.out == ""
        assert "not reachable by rsync" in captured.err

    def test_backup_states_the_version_on_stdout_and_reports_the_push_on_stderr(
        self, database, repository, capfd
    ):
        assert main(["backup", str(database), "--destination", repository]) == 0
        captured = capfd.readouterr()
        assert re.fullmatch(r"version 1 of .+\n", captured.out)
        assert "pushing 5 object(s)" in captured.err
        assert "push finished in " in captured.err
        assert remote_versions(repository, log=None) == [1]

    def test_backup_without_a_push_states_the_version_on_stdout(self, database, repository, capfd):
        assert main(["backup", str(database), "--destination", repository, "--dry-run"]) == 0
        captured = capfd.readouterr()
        assert re.fullmatch(r"planned version 1 of .+\n", captured.out)
        assert local_versions(database) == []
        assert main(["backup", str(database)]) == 0
        captured = capfd.readouterr()
        assert re.fullmatch(r"version 1 of .+\n", captured.out)
        assert local_versions(database) == [1]
        assert remote_versions(repository, log=None) == []

    def test_verify_prints_each_finding_on_stdout(self, database, repository, capfd):
        version = create_backup(database, log=None)
        push_backup(database, repository, log=None)
        objects: list[str] = []
        for entry in version.manifest["files"]:
            if entry["path"] != "README.md" and entry["sha256"] not in objects:
                objects.append(entry["sha256"])
        missing, truncated, corrupted = objects[:3]
        Path(repository, _object_path(missing)).unlink()
        short = Path(repository, _object_path(truncated))
        short.write_bytes(short.read_bytes()[:-1])
        other = Path(repository) / _object_path(corrupted)
        data = other.read_bytes()
        other.write_bytes(bytes([data[0] ^ 0xFF]) + data[1:])
        readme = database / "README.md"
        readme.write_bytes(b"X" * readme.stat().st_size)
        command = ["verify", "--checksum", str(database), "--destination", repository]
        assert main([*command, "--quiet"]) == 1
        captured = capfd.readouterr()
        assert captured.err == ""
        lines = captured.out.splitlines()
        assert lines[0].startswith(f"verify version 1 against {repository}: FAILED — ")
        assert lines[1:] == [
            f"  missing: {missing[:2]}/{missing}",
            f"  size mismatch: {truncated[:2]}/{truncated}",
            f"  checksum mismatch: {corrupted[:2]}/{corrupted}",
            "  not judgeable, changed locally since the version was recorded: README.md",
        ]
        # reported: the summary moves to stderr, the findings stay on stdout
        assert main(command) == 1
        captured = capfd.readouterr()
        assert captured.out.splitlines() == lines[1:]
        assert captured.err.splitlines()[-1] == lines[0]
