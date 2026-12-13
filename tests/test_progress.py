"""Tests for shared time-based progress reporting, stream routing, hashing
callbacks, and quick-signature cache selection."""

from __future__ import annotations

from io import StringIO
from pathlib import Path
import subprocess
import sys

from stellarlib.database.signature_cache import SIGNATURE_CACHE_NAME, SignatureCache, active_cache
from stellarlib.integrity import sha256_bytes, sha256_file
from stellarlib.progress import (
    Progress,
    child_stdout,
    discard,
    is_off,
    reporter,
    say,
    say_err,
)


class TestProgress:
    def test_item_loop_reports_by_time(self):
        now = [0.0]
        lines: list[str] = []
        progress = Progress(
            lines.append, "verified", "objects", total=10, total_bytes=100, clock=lambda: now[0]
        )
        progress.step(10)
        assert lines == []
        now[0] = 29.9
        progress.step(10)
        assert lines == []
        now[0] = 30.0
        progress.step(10)
        assert lines == ["verified 3 of 10 objects (30 of 100 bytes) in 30 s"]

    def test_mid_item_advance_emits_for_slow_file_and_finish_item_keeps_bytes_exact(self):
        now = [0.0]
        lines: list[str] = []
        progress = Progress(
            lines.append,
            "hashed",
            "files",
            total=2,
            total_bytes=1000,
            every=30.0,
            clock=lambda: now[0],
        )
        before = progress.size
        progress.advance(300)
        assert lines == []
        now[0] = 30.0
        progress.advance(300)
        assert lines == ["hashed 0 of 2 files (600 of 1,000 bytes) in 30 s"]
        now[0] = 40.0
        progress.advance(100)
        progress.finish_item(700, before)
        assert progress.count == 1
        assert progress.size == 700
        # cache-hit item: zero advance calls, finish_item adds the full size
        before = progress.size
        now[0] = 60.0
        progress.finish_item(300, before)
        assert progress.count == 2
        assert progress.size == 1000
        assert lines[-1] == "hashed 2 of 2 files (1,000 of 1,000 bytes) in 60 s"

    def test_zero_interval_reports_once_per_item_not_per_chunk(self):
        lines: list[str] = []
        progress = Progress(
            lines.append,
            "hashed",
            "files",
            total=2,
            total_bytes=200,
            every=0.0,
        )
        for _ in range(2):
            before = progress.size
            progress.advance(40)
            progress.advance(60)
            progress.finish_item(100, before)
        assert len(lines) == 2
        assert lines[0].startswith("hashed 1 of 2 files (100 of 200 bytes)")
        assert lines[1].startswith("hashed 2 of 2 files (200 of 200 bytes)")

    def test_bytes_only_stream_with_and_without_total(self):
        now = [0.0]
        known: list[str] = []
        p1 = Progress(
            known.append, "downloaded", total_bytes=1000, every=30.0, clock=lambda: now[0]
        )
        p1.advance(400)
        assert known == []
        now[0] = 30.0
        p1.advance(200)
        assert known == ["downloaded 600 of 1,000 bytes in 30 s"]

        now[0] = 0.0
        unknown: list[str] = []
        p2 = Progress(unknown.append, "downloaded", every=30.0, clock=lambda: now[0])
        now[0] = 30.0
        p2.advance(512)
        assert unknown == ["downloaded 512 bytes in 30 s"]


class TestOffSwitch:
    def test_none_selects_the_discard_and_nothing_else_is_off(self):
        lines: list[str] = []
        log = lines.append
        assert reporter(None) is discard
        assert reporter(log) is log
        assert is_off(None)
        assert is_off(discard)
        assert not is_off(log)
        assert not is_off(say)
        assert not is_off(say_err)

    def test_the_discard_counts_and_prints_nothing(self, monkeypatch, capsys):
        monkeypatch.setattr("stellarlib.progress.PROGRESS_EVERY", 0.0)
        progress = Progress(discard, "hashed", "files", total=2, total_bytes=200)
        progress.step(100)
        progress.step(100)
        assert (progress.count, progress.size) == (2, 200)
        captured = capsys.readouterr()
        assert (captured.out, captured.err) == ("", "")

    def test_say_writes_stdout_and_say_err_writes_stderr(self, capsys):
        say("result line")
        say_err("progress line")
        captured = capsys.readouterr()
        assert captured.out == "result line\n"
        assert captured.err == "progress line\n"


class TestChildStdout:
    def test_off_means_nowhere_and_any_other_log_inherits(self):
        assert child_stdout(None) == subprocess.DEVNULL
        assert child_stdout(discard) == subprocess.DEVNULL
        assert child_stdout(say) is None
        assert child_stdout(lambda _: None) is None

    def test_say_err_sends_the_child_to_standard_error(self, monkeypatch):
        stream = StringIO()
        stream.fileno = lambda: 5  # type: ignore[method-assign]
        monkeypatch.setattr(sys, "stderr", stream)
        assert child_stdout(say_err) == 5

    def test_a_standard_error_without_a_descriptor_gives_the_process_own(self, monkeypatch):
        monkeypatch.setattr(sys, "stderr", StringIO())
        assert child_stdout(say_err) == 2


class TestSha256AndCacheCallbacks:
    def test_on_bytes_reports_every_chunk(self, tmp_path: Path):
        data = b"abcdefghij" * 25
        path = tmp_path / "data.bin"
        path.write_bytes(data)
        chunks: list[int] = []
        digest = sha256_file(path, chunk_size=64, on_bytes=chunks.append)
        assert digest == sha256_bytes(data)
        assert sum(chunks) == len(data)
        assert len(chunks) == 4

    def test_signature_cache_sha256_forwards_on_bytes_on_miss_only(self, tmp_path: Path):
        data = b"0123456789" * 10
        path = tmp_path / "sample.bin"
        path.write_bytes(data)
        cache = SignatureCache(tmp_path, writable=False)
        chunks: list[int] = []
        first = cache.sha256(path, on_bytes=chunks.append)
        assert first == sha256_bytes(data)
        assert sum(chunks) == len(data)
        # second call hits in memory and does not re-read; writable=False writes no file
        chunks.clear()
        assert cache.sha256(path, on_bytes=chunks.append) == first
        assert chunks == []
        cache.save_if_dirty()
        assert not (tmp_path / SIGNATURE_CACHE_NAME).exists()

    def test_active_cache_modes(self, tmp_path: Path):
        active, own = active_cache(tmp_path, True, writable=False)
        assert active is own
        assert isinstance(active, SignatureCache)
        assert active_cache(tmp_path, False) == (None, None)
        assert active_cache(tmp_path, None) == (None, None)
        external = SignatureCache(tmp_path, writable=False)
        assert active_cache(tmp_path, external) == (external, None)
