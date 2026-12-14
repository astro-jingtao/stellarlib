"""Offline tests of the database CLI tools — build_database, db_status,
db_verify, db_transfer: their streams, ``--quiet``, flags, and exit codes
(the backup tool's are tested beside the backup machinery, in
test_backup.py)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest
from tools.database import db_status as db_status_mod
from tools.database.build_database import main as build_main
from tools.database.db_status import main as status_main
from tools.database.db_transfer import main as transfer_main
from tools.database.db_verify import main as verify_main

import stellarlib
import stellarlib.database.build as build_mod
from stellarlib.database.build import FetchOptions, build_database, register_local_product
from stellarlib.database.scan import ADAPTERS
from stellarlib.database.transfer.export import export_database, rsync_command, run_rsync

TOOLS = Path(__file__).parent.parent / "tools" / "database"
STELIB_DATA = Path(__file__).parent / "data" / "stelib"
STELIB_FILES = [
    STELIB_DATA / "cor_sp" / "HD002857_V3.2.fits",
    STELIB_DATA / "cor_sp" / "HD006268_V3.2.fits",
    STELIB_DATA / "table.dat",
]
BOSZ_DATA = Path(__file__).parent / "data" / "bosz"
SOLAR_FILE = "bosz2024_ms_t3500_g+1.0_m+0.00_a+0.00_c+0.00_v2_r500_resam.txt.gz"
SCRIPT_NAME = "hlsp_bosz_bosz2024_sim_r500_m+0.00_v1_bulkdl.sh"
_MAST = "https://archive.stsci.edu/hlsps/bosz/bosz2024"


class _FakeResponse:
    def __init__(self, status_code: int, content: bytes) -> None:
        self.status_code = status_code
        self._content = content

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int):
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i : i + chunk_size]


class _FakeSession:
    def __init__(self, mapping: dict[str, bytes]) -> None:
        self.mapping = mapping

    def get(self, url: str, stream=True, timeout=None):
        if url in self.mapping:
            return _FakeResponse(200, self.mapping[url])
        return _FakeResponse(404, b"")

    def close(self) -> None:
        pass


def _bosz_session() -> _FakeSession:
    script = (
        "#!/bin/sh\n"
        f'curl -f --create-dirs --output "r500/m+0.00/{SOLAR_FILE}" '
        f'"{_MAST}/r500/m+0.00/{SOLAR_FILE}"\n'
    ).encode()
    return _FakeSession(
        {
            f"{_MAST}/download_scripts/{SCRIPT_NAME}": script,
            f"{_MAST}/r500/m+0.00/{SOLAR_FILE}": (BOSZ_DATA / SOLAR_FILE).read_bytes(),
        }
    )


def _built_bosz_db(root: Path) -> Path:
    build_database(
        root,
        declarations=[{"family": "bosz"}],
        select=["bosz/r500/m+0.00"],
        log=None,
        fetch=FetchOptions(session=_bosz_session()),
    )
    return root


def _registered_stelib_db(root: Path, label: str = "a") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    register_local_product(root, "stelib", label, STELIB_FILES, note="cli fixture", log=None)
    return root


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


class TestCliHelp:
    @pytest.mark.parametrize(
        "script",
        ["build_database.py", "db_backup.py", "db_status.py", "db_transfer.py", "db_verify.py"],
    )
    def test_each_tool_runs_by_path_as_documented(self, script):
        result = subprocess.run(
            [sys.executable, str(TOOLS / script), "--help"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert (result.returncode, result.stderr) == (0, "")
        assert result.stdout.startswith("usage:")


class TestBuildCli:
    def test_dry_run_reports_plan_on_stderr_and_leaves_stdout_empty(self, tmp_path, capsys):
        db = tmp_path / "db"
        assert (
            build_main(
                [str(db), "--families", "tlusty", "--select", "tlusty/OSTAR2002/G", "--dry-run"]
            )
            == 0
        )
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "tlusty/OSTAR2002/G: incomplete" in captured.err
        assert "total: 1 product(s)" in captured.err
        assert not (db / "design.json").exists()

    def test_quiet_dry_run_is_refused(self, tmp_path, capsys):
        assert (
            build_main([str(tmp_path / "db"), "--families", "tlusty", "--dry-run", "--quiet"]) == 2
        )
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == (
            "error: a dry run is all reporting, which --quiet turns off; drop --quiet\n"
        )

    def test_family_tokens_reach_the_blueprint_as_declared(self, tmp_path, monkeypatch):
        seen: list = []

        def record(database, *, declarations=None, **kwargs):
            seen.append(declarations)

        monkeypatch.setattr(stellarlib, "build_database", record)
        monkeypatch.setattr(ADAPTERS["stelib"], "channels", ("adac", "cds"))
        db = str(tmp_path / "db")
        tokens = ["bosz", "tlusty", "stelib=adac"]
        assert build_main([db, "--families", *tokens, "--dry-run"]) == 0
        assert build_main([db, "--families", "stelib", "--dry-run"]) == 0
        assert build_main([db, "--dry-run"]) == 0
        assert seen == [
            [{"family": "bosz"}, {"family": "tlusty"}, {"family": "stelib", "source": "adac"}],
            [{"family": "stelib"}],
            None,
        ]

    def test_a_family_declaration_survives_the_real_dry_run(self, tmp_path, capsys):
        db = tmp_path / "db"
        assert build_main([str(db), "--families", "stelib", "--dry-run"]) == 0
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "stelib/library/all: incomplete" in captured.err
        assert not (db / "design.json").exists()

    @pytest.mark.parametrize(
        ("token", "message"),
        [
            ("bosz=adac", "error: family 'bosz' has no selectable channel; drop '=adac'"),
            ("stelib=adac", "error: family 'stelib' has no selectable channel; drop '=adac'"),
            (
                "nope",
                "error: unknown family 'nope'; known: ['basel', 'bosz', 'miles', 'stelib', "
                "'tlusty']",
            ),
            (
                "=adac",
                "error: unknown family ''; known: ['basel', 'bosz', 'miles', 'stelib', 'tlusty']",
            ),
        ],
    )
    def test_refused_family_tokens_name_the_reason(self, tmp_path, capsys, token, message):
        assert build_main([str(tmp_path / "db"), "--families", token, "--dry-run"]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == message + "\n"
        assert not (tmp_path / "db" / "design.json").exists()

    def test_build_reports_on_stderr_and_quiet_silences_all_reporting(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(build_mod, "_new_fetch_session", _bosz_session)
        db = tmp_path / "db"
        assert build_main([str(db), "--families", "bosz", "--select", "bosz/r500/m+0.00"]) == 0
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "fetching " in captured.err
        assert "refreshed database.json" in captured.err

        db_quiet = tmp_path / "db-quiet"
        assert (
            build_main(
                [
                    str(db_quiet),
                    "--families",
                    "bosz",
                    "--select",
                    "bosz/r500/m+0.00",
                    "--quiet",
                ]
            )
            == 0
        )
        captured = capsys.readouterr()
        assert (captured.out, captured.err) == ("", "")
        assert (db_quiet / "bosz" / "r500" / "m+0.00" / SOLAR_FILE).is_file()


class TestStatusCli:
    def test_default_mode_prints_digest_on_stdout_and_progress_on_stderr(self, tmp_path, capsys):
        db = _built_bosz_db(tmp_path / "db")
        assert status_main([str(db), "--no-cache"]) == 0
        captured = capsys.readouterr()
        assert captured.out.startswith(f"database: {db}\n")
        assert captured.out.endswith(f"wrote {db / 'db_status.md'} and {db / 'db_status.json'}\n")
        assert "scanning 1 product(s)" not in captured.out
        assert "scanning 1 product(s)" in captured.err
        assert "scanned 1 product(s) in " in captured.err
        assert (db / "db_status.md").is_file()
        assert (db / "db_status.json").is_file()

    def test_quiet_keeps_stdout_identical_and_silences_stderr(self, tmp_path, capsys):
        db = _built_bosz_db(tmp_path / "db")
        assert status_main([str(db), "--no-cache"]) == 0
        loud = capsys.readouterr().out
        assert status_main([str(db), "--no-cache", "--quiet"]) == 0
        captured = capsys.readouterr()
        assert captured.out == loud
        assert captured.err == ""

    @pytest.mark.parametrize("stdout_args", [["--stdout"], ["--stdout", "md"]])
    def test_stdout_md_prints_markdown_alone_and_progress_on_stderr(
        self, tmp_path, capsys, stdout_args
    ):
        db = _built_bosz_db(tmp_path / "db")
        (db / "db_status.md").unlink()
        (db / "db_status.json").unlink()
        assert status_main([str(db), "--no-cache", *stdout_args]) == 0
        captured = capsys.readouterr()
        assert captured.out.startswith("# stellarlib database status\n")
        assert captured.out.endswith("\n")
        assert "scanning " not in captured.out
        assert "scanning 1 product(s)" in captured.err
        assert not (db / "db_status.md").exists()
        assert not (db / "db_status.json").exists()

    @pytest.mark.parametrize("quiet", [False, True])
    def test_stdout_json_prints_json_alone(self, tmp_path, capsys, quiet):
        db = _built_bosz_db(tmp_path / "db")
        (db / "db_status.md").unlink()
        (db / "db_status.json").unlink()
        flags = [str(db), "--no-cache", "--stdout", "json", *(["--quiet"] if quiet else [])]
        assert status_main(flags) == 0
        captured = capsys.readouterr()
        assert captured.out.endswith("\n")
        payload = json.loads(captured.out)
        assert payload["root"] == str(db)
        assert ("scanning 1 product(s)" in captured.err) == (not quiet)
        assert not (db / "db_status.md").exists()
        assert not (db / "db_status.json").exists()

    @pytest.mark.parametrize("quiet", [False, True])
    def test_md_output_writes_markdown_and_nothing_into_database(self, tmp_path, capsys, quiet):
        db = _built_bosz_db(tmp_path / "db")
        (db / "db_status.md").unlink()
        (db / "db_status.json").unlink()
        assert status_main([str(db), "--no-cache", "--stdout"]) == 0
        markdown = capsys.readouterr().out
        target = tmp_path / "notes" / "status.md"
        flags = [str(db), "--no-cache", "--md-output", str(target), *(["--quiet"] if quiet else [])]
        assert status_main(flags) == 0
        captured = capsys.readouterr()
        assert target.read_text(encoding="utf-8") == markdown
        assert captured.out == f"wrote {target}\n"
        assert ("scanning 1 product(s)" in captured.err) == (not quiet)
        assert not (db / "db_status.md").exists()
        assert not (db / "db_status.json").exists()

    @pytest.mark.parametrize("quiet", [False, True])
    def test_json_output_writes_json_and_nothing_into_database(self, tmp_path, capsys, quiet):
        db = _built_bosz_db(tmp_path / "db")
        (db / "db_status.md").unlink()
        (db / "db_status.json").unlink()
        assert status_main([str(db), "--no-cache", "--stdout", "json"]) == 0
        expected_json = json.loads(capsys.readouterr().out)
        target = tmp_path / "notes" / "status.json"
        flags = [
            str(db),
            "--no-cache",
            "--json-output",
            str(target),
            *(["--quiet"] if quiet else []),
        ]
        assert status_main(flags) == 0
        captured = capsys.readouterr()
        written_text = target.read_text(encoding="utf-8")
        assert written_text.endswith("\n")
        assert json.loads(written_text) == expected_json
        assert captured.out == f"wrote {target}\n"
        assert ("scanning 1 product(s)" in captured.err) == (not quiet)
        assert not (db / "db_status.md").exists()
        assert not (db / "db_status.json").exists()

    def test_md_output_and_json_output_together_scan_once_and_replace_existing(
        self, tmp_path, capsys, monkeypatch
    ):
        db = _built_bosz_db(tmp_path / "db")
        (db / "db_status.md").unlink()
        (db / "db_status.json").unlink()
        scan_calls = 0
        real_scan = db_status_mod.scan_database

        def counting_scan(*args, **kwargs):
            nonlocal scan_calls
            scan_calls += 1
            return real_scan(*args, **kwargs)

        monkeypatch.setattr(db_status_mod, "scan_database", counting_scan)
        md_target = tmp_path / "out" / "status.md"
        json_target = tmp_path / "out" / "status.json"
        md_target.parent.mkdir()
        md_target.write_text("stale\n", encoding="utf-8")
        json_target.write_text('{"stale": true}\n', encoding="utf-8")
        assert (
            status_main(
                [
                    str(db),
                    "--no-cache",
                    "--md-output",
                    str(md_target),
                    "--json-output",
                    str(json_target),
                    "--quiet",
                ]
            )
            == 0
        )
        captured = capsys.readouterr()
        assert scan_calls == 1
        assert captured.out == f"wrote {md_target} and {json_target}\n"
        assert captured.err == ""
        assert md_target.read_text(encoding="utf-8").startswith("# stellarlib database status\n")
        assert json.loads(json_target.read_text(encoding="utf-8"))["root"] == str(db)
        assert not (db / "db_status.md").exists()
        assert not (db / "db_status.json").exists()

    def test_no_cache_detects_same_size_same_mtime_corruption(self, tmp_path, capsys):
        db = _built_bosz_db(tmp_path / "db")
        part = db / "bosz" / "r500" / "m+0.00" / SOLAR_FILE
        st = part.stat()
        raw = bytearray(part.read_bytes())
        raw[0] ^= 0xFF
        part.write_bytes(bytes(raw))
        os.utime(part, ns=(st.st_atime_ns, st.st_mtime_ns))

        assert status_main([str(db), "--stdout", "json", "--quiet"]) == 0
        cached = json.loads(capsys.readouterr().out)
        mirror = next(p for p in cached["products"] if p["product"] == "bosz/r500/m+0.00")
        assert mirror["state"] == "complete"

        assert status_main([str(db), "--no-cache", "--stdout", "json", "--quiet"]) == 0
        forced = json.loads(capsys.readouterr().out)
        mirror = next(p for p in forced["products"] if p["product"] == "bosz/r500/m+0.00")
        assert mirror["state"] == "incomplete"

    @pytest.mark.parametrize(
        "extra",
        [
            ["--stdout", "--md-output", "status.md"],
            ["--stdout", "--json-output", "status.json"],
            ["--stdout", "md", "--md-output", "status.md"],
            ["--stdout", "json", "--json-output", "status.json"],
            ["--stdout", "json", "--md-output", "status.md", "--json-output", "status.json"],
        ],
    )
    def test_stdout_excludes_file_outputs(self, tmp_path, extra):
        with pytest.raises(SystemExit) as exc:
            status_main([str(tmp_path), *extra])
        assert exc.value.code == 2

    def test_same_path_unknown_format_and_legacy_output_are_refused(self, tmp_path):
        shared = tmp_path / "status.out"
        with pytest.raises(SystemExit) as exc:
            status_main([str(tmp_path), "--md-output", str(shared), "--json-output", str(shared)])
        assert exc.value.code == 2
        with pytest.raises(SystemExit) as exc:
            status_main([str(tmp_path), "--stdout", "yaml"])
        assert exc.value.code == 2
        with pytest.raises(SystemExit) as exc:
            status_main([str(tmp_path), "--output", "status.md"])
        assert exc.value.code == 2

    def test_a_missing_database_and_an_unreadable_blueprint_exit_two(self, tmp_path, capsys):
        missing = tmp_path / "missing"
        assert status_main([str(missing)]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == f"error: {missing} is not a database directory\n"

        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "design.json").write_text('{"schema": "nope", "blueprint": []}', encoding="utf-8")
        assert status_main([str(broken)]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == (
            f"error: {broken / 'design.json'}: unknown design schema 'nope' "
            "(expected 'stellarlib-design/2')\n"
        )
        assert not (broken / "db_status.md").exists()


class TestVerifyCli:
    def test_ok_and_quiet_streams(self, tmp_path, capsys):
        db = _built_bosz_db(tmp_path / "db")
        assert verify_main([str(db), "--select", "bosz/r500/m+0.00"]) == 0
        captured = capsys.readouterr()
        assert captured.out.startswith(f"verify {db}: OK — 1 product(s), 2 verified")
        assert "verify bosz/r500/m+0.00" in captured.err

        assert verify_main([str(db), "--select", "bosz/r500/m+0.00", "--quiet"]) == 0
        quiet = capsys.readouterr()
        assert quiet.out == captured.out
        assert quiet.err == ""

    def test_nonconforming_exits_one_and_no_cache_catches_silent_corruption(self, tmp_path, capsys):
        db = _built_bosz_db(tmp_path / "db")
        part = db / "bosz" / "r500" / "m+0.00" / SOLAR_FILE
        st = part.stat()
        raw = bytearray(part.read_bytes())
        raw[0] ^= 0xFF
        part.write_bytes(bytes(raw))
        os.utime(part, ns=(st.st_atime_ns, st.st_mtime_ns))

        assert verify_main([str(db), "--select", "bosz/r500/m+0.00", "--quiet"]) == 0
        capsys.readouterr()
        assert verify_main([str(db), "--select", "bosz/r500/m+0.00", "--no-cache", "--quiet"]) == 1
        captured = capsys.readouterr()
        assert f"verify {db}: FAILED — " in captured.out
        assert f"  nonconforming: bosz/r500/m+0.00/{SOLAR_FILE}:" in captured.out
        assert captured.err == ""

    def test_missing_blueprint_exits_two_on_stderr(self, tmp_path, capsys):
        assert verify_main([str(tmp_path)]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert (
            captured.err
            == "error: no blueprint declared: verify_database judges parts against the "
            "database's design.json — declare it once with build_database(declarations=["
            "{'family': ...}], ...)\n"
        )

    def test_a_missing_database_exits_two_on_stderr(self, tmp_path, capsys):
        missing = tmp_path / "missing"
        assert verify_main([str(missing), "--quiet"]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == f"error: {missing} is not a database directory\n"


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync is not on PATH")
class TestTransferCli:
    def test_export_and_error_streams(self, tmp_path, capsys):
        db = _registered_stelib_db(tmp_path / "db")
        assert transfer_main(["export", str(db), "--name", "send", "--checksums", "all"]) == 0
        captured = capsys.readouterr()
        plan = db / "export" / "send" / "transfer.json"
        assert captured.out.startswith(f"wrote {plan} (1 products, ")
        assert "scanning 1 product(s)" in captured.err
        assert "exported 1 product(s)" in captured.err

        assert transfer_main(["export", str(db), "--name", "send"]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.splitlines()[-1].startswith(f"error: {plan.parent} already exists")

    def test_rsync_command_and_exec_streams(self, tmp_path, monkeypatch, capfd):
        db = _registered_stelib_db(tmp_path / "db")
        export_database(db, name="send", log=None)
        assert (
            transfer_main(["rsync", str(db), "--name", "send", "--destination", "host:/db/"]) == 0
        )
        captured = capfd.readouterr()
        assert captured.out == rsync_command(db, db / "export" / "send", "host:/db/") + "\n"
        assert captured.err == ""

        _wrap_rsync(tmp_path, monkeypatch, 'echo "rsync has run"')
        receiver = tmp_path / "receiver"
        receiver.mkdir()
        assert (
            transfer_main(
                ["rsync", str(db), "--name", "send", "--destination", f"{receiver}/", "--exec"]
            )
            == 0
        )
        captured = capfd.readouterr()
        assert captured.out == rsync_command(db, db / "export" / "send", f"{receiver}/") + "\n"
        assert "rsync -ar --progress" in captured.err
        assert "rsync has run" in captured.err
        assert "rsync finished in " in captured.err

    def test_merge_verify_and_refresh_streams(self, tmp_path, capsys):
        source = _registered_stelib_db(tmp_path / "src")
        target = tmp_path / "dst"
        target.mkdir()
        assert transfer_main(["merge", str(source), str(target)]) == 0
        captured = capsys.readouterr()
        assert captured.out.startswith(f"merge {source} -> {target}")
        assert "merging 1 product(s) from" in captured.err

        export_database(target, name="v", log=None)
        plan = target / "export" / "v" / "transfer.json"
        assert transfer_main(["verify", str(target), "--plan", str(plan)]) == 0
        captured = capsys.readouterr()
        assert captured.out.startswith(f"verify {target} against {plan}: OK — ")
        assert captured.out.count("\n") == 1
        assert "verifying " in captured.err

        assert transfer_main(["refresh", str(target)]) == 0
        captured = capsys.readouterr()
        assert captured.out == ""
        assert (
            "refreshed database.json, README.md, unified-parameters.md, db_status.*" in captured.err
        )

    def test_quiet_silences_reporting_across_all_subcommands(self, tmp_path, monkeypatch, capfd):
        db = _registered_stelib_db(tmp_path / "db")
        merged = tmp_path / "merged"
        merged.mkdir()
        receiver = tmp_path / "receiver"
        receiver.mkdir()
        _wrap_rsync(tmp_path, monkeypatch, 'echo "rsync has run"')
        commands = [
            ["export", str(db), "--name", "send", "--quiet"],
            [
                "rsync",
                str(db),
                "--name",
                "send",
                "--destination",
                f"{receiver}/",
                "--exec",
                "--quiet",
            ],
            ["merge", str(db), str(merged), "--verify", "--quiet"],
            [
                "verify",
                str(receiver),
                "--plan",
                str(receiver / "export" / "send" / "transfer.json"),
                "--quiet",
            ],
            ["refresh", str(db), "--quiet"],
        ]
        for command in commands:
            assert transfer_main(command) == 0, command
        captured = capfd.readouterr()
        assert captured.err == ""
        assert "rsync has run" not in captured.out
        out = captured.out.splitlines()
        plan = db / "export" / "send" / "transfer.json"
        assert out[0].startswith(f"wrote {plan} (1 products, ")
        assert out[1] == rsync_command(db, db / "export" / "send", f"{receiver}/")
        assert out[2].startswith(f"merge {db} -> {merged} (verify): 1 product(s) merged whole")
        assert out[4].startswith(f"verify {receiver} against ")
        # error still reaches stderr alone
        assert transfer_main(["export", str(db), "--name", "send", "--quiet"]) == 2
        captured = capfd.readouterr()
        assert captured.out == ""
        assert captured.err.startswith(f"error: {plan.parent} already exists")

    def test_verify_prints_each_finding_and_exits_one(self, tmp_path, capfd):
        db = _registered_stelib_db(tmp_path / "db")
        export_database(db, name="send", log=None)
        receiver = tmp_path / "receiver"
        receiver.mkdir()
        run_rsync(db, db / "export" / "send", f"{receiver}/", log=None)
        plan = receiver / "export" / "send" / "transfer.json"
        command = ["verify", str(receiver), "--plan", str(plan), "--quiet"]
        assert transfer_main(command) == 0
        capfd.readouterr()
        product = receiver / "stelib" / "library" / "a"
        (product / "HD002857_V3.2.fits").unlink()
        sha = product / "HD006268_V3.2.fits"
        sha.write_bytes(sha.read_bytes()[:-8] + b"deadbeef")
        table = product / "table.dat"
        table.write_bytes(table.read_bytes()[:-1])
        assert transfer_main(command) == 1
        captured = capfd.readouterr()
        assert captured.err == ""
        lines = captured.out.splitlines()
        assert lines[0].startswith(f"verify {receiver} against {plan}: FAILED — ")
        # a truncated file fails both independent checks and is listed under each
        assert lines[1:] == [
            "  missing: stelib/library/a/HD002857_V3.2.fits",
            "  size mismatch: stelib/library/a/table.dat",
            "  sha mismatch: stelib/library/a/HD006268_V3.2.fits",
            "  sha mismatch: stelib/library/a/table.dat",
        ]


class TestTransferCliErrors:
    """The exit-2 paths: each usage error reaches stderr alone."""

    def test_usage_errors_exit_two_on_stderr_alone(self, tmp_path, capsys):
        missing = tmp_path / "missing"
        commands = [
            ["export", str(missing)],
            ["rsync", str(missing), "--destination", "host:/db/"],
            ["verify", str(tmp_path), "--plan", str(missing / "transfer.json")],
            ["refresh", str(missing)],
            ["merge", str(missing), str(tmp_path)],
            ["merge", str(tmp_path), str(missing)],
            ["merge", str(tmp_path), str(tmp_path)],
        ]
        for command in commands:
            assert transfer_main([*command, "--quiet"]) == 2, command
        captured = capsys.readouterr()
        assert captured.out == ""
        assert [line.split(": ", 1)[1] for line in captured.err.splitlines()] == [
            f"{missing} is not a database directory",
            f"{missing / 'export' / 'selection'} carries no files.rsync — export first",
            f"[Errno 2] No such file or directory: {str(missing / 'transfer.json')!r}",
            f"{missing} is not a database directory; build one first with "
            "stellarlib.build_database(database=...)",
            f"{missing} is not a database directory",
            f"{missing} is not a database directory; create it (or build its blueprint) first",
            "source and target are the same database",
        ]

    def test_exec_without_rsync_on_path_exits_three(self, tmp_path, monkeypatch, capfd):
        db = _registered_stelib_db(tmp_path / "db")
        export_database(db, log=None)
        monkeypatch.setenv("PATH", str(tmp_path / "no-bin"))
        command = ["rsync", str(db), "--destination", "host:/db/", "--exec"]
        assert transfer_main(command) == 3
        captured = capfd.readouterr()
        assert captured.out == rsync_command(db, db / "export" / "selection", "host:/db/") + "\n"
        assert captured.err.splitlines() == [
            "error: rsync is not on PATH; use the copy channel (merge_database) instead"
        ]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script stand-in")
    def test_exec_reports_the_status_of_a_failing_rsync(self, tmp_path, monkeypatch, capfd):
        db = _registered_stelib_db(tmp_path / "db")
        export_database(db, log=None)
        standin = tmp_path / "failing-bin"
        standin.mkdir()
        (standin / "rsync").write_text(
            '#!/bin/sh\necho "rsync: read errors mapping files" >&2\nexit 23\n', encoding="utf-8"
        )
        (standin / "rsync").chmod(0o755)
        monkeypatch.setenv("PATH", f"{standin}{os.pathsep}{os.environ['PATH']}")
        command = ["rsync", str(db), "--destination", "host:/db/", "--exec", "--quiet"]
        assert transfer_main(command) == 2
        captured = capfd.readouterr()
        assert captured.out == rsync_command(db, db / "export" / "selection", "host:/db/") + "\n"
        assert captured.err.splitlines() == [
            "rsync: read errors mapping files",  # rsync's own stderr, inherited
            "error: rsync exited with status 23",
        ]

    def test_a_conflicting_part_exits_one_and_states_it_on_stdout(self, tmp_path, capsys):
        source = _registered_stelib_db(tmp_path / "src")
        target = tmp_path / "tgt"
        target.mkdir()
        tampered = tmp_path / "tampered"
        tampered.mkdir()
        for path in STELIB_FILES:
            shutil.copy2(path, tampered / path.name)
        (tampered / "HD002857_V3.2.fits").write_bytes(b"different bytes")
        register_local_product(
            target,
            "stelib",
            "a",
            [tampered / path.name for path in STELIB_FILES],
            note="cli fixture",
            log=None,
        )
        manifest = (target / "stelib" / "library" / "a" / "MANIFEST.json").read_text("utf-8")
        assert transfer_main(["merge", str(source), str(target), "--quiet"]) == 1
        captured = capsys.readouterr()
        assert captured.err == ""
        lines = captured.out.splitlines()
        assert lines[0].startswith(f"merge {source} -> {target}")
        assert lines[1].startswith("conflicts 1;")
        assert lines[2].startswith("  conflict stelib/library/a/HD002857_V3.2.fits: source ")
        assert lines[2].endswith(" (target untouched)")
        assert (target / "stelib" / "library" / "a" / "MANIFEST.json").read_text(
            encoding="utf-8"
        ) == manifest
