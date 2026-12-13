"""Time-based progress reporting for long-running database operations."""

from __future__ import annotations

from collections.abc import Callable
import subprocess
import sys
import time

__all__ = [
    "PROGRESS_EVERY",
    "Progress",
    "child_stdout",
    "discard",
    "is_off",
    "reporter",
    "say",
    "say_err",
]

#: seconds between mid-loop progress lines
PROGRESS_EVERY: float = 30.0


def discard(line: str) -> None:
    """The log that says nothing: what a caller selects with ``log=None``."""


def reporter(log: Callable[[str], None] | None) -> Callable[[str], None]:
    """The callable to log with.

    Parameters
    ----------
    log : callable or None
        The callable itself, or :func:`discard` when the caller passed
        ``None`` and turned the reporting off.
    """
    return discard if log is None else log


def is_off(log: Callable[[str], None] | None) -> bool:
    """Whether the reporting is off.

    Parameters
    ----------
    log : callable or None
        ``None``, or the :func:`discard` a ``log=None`` caller selected
        through :func:`reporter` — a child process's own progress then
        goes nowhere too.
    """
    return log is None or log is discard


def say(line: str) -> None:
    """A line on standard output, written out at once: used by the
    command-line tools for a command's result (so redirected logs keep
    their order beside standard-error output) and available to callers
    that want library reporting on standard output."""
    print(line, flush=True)


def say_err(line: str) -> None:
    """The default log of the library and command-line tools: :func:`say`
    on standard error, so stdout stays free for data and command results;
    a child process's own progress follows it (:func:`child_stdout`)."""
    print(line, file=sys.stderr, flush=True)


def child_stdout(log: Callable[[str], None] | None) -> int | None:
    """Where a child process's own progress goes.

    rsync prints the progress of its ``--progress`` on its standard
    output, so a run on the library's behalf sends that output where its
    reporting goes: nowhere when the reporting is off, standard error
    beside :func:`say_err` (the default), and the inherited standard
    output for every other log.

    Parameters
    ----------
    log : callable or None
        The log the operation reports through.
    """
    if is_off(log):
        return subprocess.DEVNULL
    if log is not say_err:
        return None
    try:
        return sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return 2  # a replaced sys.stderr without a descriptor: the process's own


class Progress:
    """Time-based progress tracker for loops and byte streams.

    Emits a line whenever ``every`` seconds have elapsed since the
    previous report. Supports item+byte loops (:meth:`step`, with
    optional mid-item :meth:`advance` calls for multi-GB files) as well
    as bytes-only streams (``total=None``, updated via :meth:`advance`).

    Parameters
    ----------
    log : callable
        The callable each report line goes to.
    verb : str
        The first word of a report line (``"hashed"``, ``"verified"``).
    noun : str, optional
        What is counted (``"files"``, ``"objects"``); used when ``total``
        is given.
    total : int or None, optional
        The number of items expected; ``None`` for a bytes-only stream.
    total_bytes : int or None, optional
        The number of bytes expected, when known.
    every : float or callable or None, optional
        Seconds between two reports: :data:`PROGRESS_EVERY` by default,
        read dynamically so tests can override it; a callable is asked
        each time.
    clock : callable, optional
        The clock read, :func:`time.monotonic` by default.
    """

    def __init__(
        self,
        log: Callable[[str], None],
        verb: str,
        noun: str = "",
        *,
        total: int | None = None,
        total_bytes: int | None = None,
        every: float | Callable[[], float] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start tracking a loop or stream at the current clock reading."""
        self._log = log
        self._verb = verb
        self._noun = noun
        self._total = total
        self._total_bytes = total_bytes
        self._every = every
        self._clock = clock
        self._started = clock()
        self._reported = self._started
        self.count = 0
        self.size = 0

    def _interval(self) -> float:
        if self._every is None:
            return PROGRESS_EVERY
        return self._every() if callable(self._every) else self._every

    def _format(self) -> str:
        if self._total is not None:
            if self._total_bytes is not None:
                return (
                    f"{self._verb} {self.count} of {self._total} {self._noun} "
                    f"({self.size:,} of {self._total_bytes:,} bytes) in {self.seconds} s"
                )
            return f"{self._verb} {self.count} of {self._total} {self._noun} in {self.seconds} s"
        if self._total_bytes is not None:
            return f"{self._verb} {self.size:,} of {self._total_bytes:,} bytes in {self.seconds} s"
        return f"{self._verb} {self.size:,} bytes in {self.seconds} s"

    def _maybe_report(self, *, allow_zero_interval: bool) -> None:
        interval = self._interval()
        if not allow_zero_interval and interval <= 0:
            return
        now = self._clock()
        if now - self._reported >= interval:
            self._log(self._format())
            self._reported = now

    def advance(self, size: int) -> None:
        """Record ``size`` bytes processed within the current item or stream."""
        self.size += size
        self._maybe_report(allow_zero_interval=self._total is None)

    def step(self, size: int = 0) -> None:
        """Record one completed item (and any remaining ``size`` bytes)."""
        self.count += 1
        self.size += size
        self._maybe_report(allow_zero_interval=True)

    def finish_item(self, expected_size: int, before_size: int) -> None:
        """Complete one item whose bytes may already have been counted via
        :meth:`advance`."""
        remaining = expected_size - (self.size - before_size)
        self.step(max(0, remaining))

    @property
    def seconds(self) -> int:
        """Whole seconds since tracking started."""
        return int(self._clock() - self._started)
