"""Progress reporting for `get_latest_files`.

One `ProgressReporter` serves one call. It holds a few counters (no history),
may be used from any thread, and calls the callback while holding its lock, so
calls never overlap and arrive in the order the counters changed.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .enums import DownloadStage
from .models import DownloadProgress

logger = logging.getLogger(__name__)

MIN_INTERVAL = 0.1  # seconds between reports that only change the numbers


class Transfer:
    """The byte count of one game file or pack being downloaded."""

    def __init__(self, reporter: ProgressReporter, expected: int):
        self._reporter = reporter
        self._expected = expected
        self._received = 0

    def add(self, count: int) -> None:
        """Count ``count`` more received bytes."""
        self._reporter._add(self, count)

    def done(self) -> None:
        """The file is complete; what was received is what it took."""
        self._reporter._settle(self)

    def fail(self) -> None:
        """The download failed; the rest is no longer expected."""
        self._reporter._settle(self)


class ProgressReporter:
    """Turns download activity into `DownloadProgress` reports.

    Args:
        callback: Receives each report. An exception from it is logged once
            and otherwise ignored.
        clock: Monotonic time in seconds, used to space number-only reports.
    """

    def __init__(
        self,
        callback: Callable[[DownloadProgress], None],
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._callback = callback
        self._clock = clock
        self._lock = threading.Lock()
        self._last_stage: DownloadStage | None = None
        self._last_sent = 0.0
        self._callback_failed = False
        self._predicted: dict[Path, int] = {}
        self._done = 0
        self._total = 0
        self._downloading = False
        self._info_done = 0
        self._info_total: int | None = None

    def stage(self, stage: DownloadStage) -> None:
        """Report a stage without numbers, unless it is already the current one."""
        with self._lock:
            if stage != self._last_stage:
                self._send(DownloadProgress(stage))

    def verifying(self) -> None:
        """Report verification, unless a batch is already downloading.

        Threads of one batch verify and download side by side; switching back
        and forth would only flicker.
        """
        with self._lock:
            if not self._downloading and self._last_stage != DownloadStage.VERIFYING:
                self._send(DownloadProgress(DownloadStage.VERIFYING))

    def expect(self, predicted: dict[Path, int]) -> None:
        """Set the estimate: destination -> bytes still to download."""
        with self._lock:
            self._predicted = dict(predicted)
            self._total = self._done + sum(self._predicted.values())

    def transfer(self, dest: Path, size: int | None) -> Transfer:
        """Start counting the download of ``dest``."""
        with self._lock:
            expected = self._predicted.pop(dest, None)
            if expected is None:
                expected = size or 0
                self._total += expected
            self._downloading = True
            self._report_download()
        return Transfer(self, expected)

    def finish_batch(self) -> None:
        """Close a batch: nothing more is expected, report the final numbers."""
        with self._lock:
            self._predicted = {}
            self._total = self._done
            if self._downloading:
                self._downloading = False
                self._send(DownloadProgress(
                    DownloadStage.DOWNLOADING, self._done, self._total,
                ))

    def info_transfer(self, total: int | None) -> Callable[[int], None]:
        """Start counting a game-info download; returns the byte adder."""
        with self._lock:
            self._info_done = 0
            self._info_total = total
            self._report_info()
        return self._add_info

    def finish_info(self) -> None:
        """Report the final numbers of the game-info download."""
        with self._lock:
            self._send(DownloadProgress(
                DownloadStage.FETCHING_GAME_INFO, self._info_done, self._info_total,
            ))

    # _report* and _send expect the lock to be held.

    def _add(self, transfer: Transfer, count: int) -> None:
        with self._lock:
            transfer._received += count
            self._done += count
            if transfer._received > transfer._expected:
                self._total += transfer._received - transfer._expected
                transfer._expected = transfer._received
            self._report_download()

    def _settle(self, transfer: Transfer) -> None:
        with self._lock:
            self._total -= transfer._expected - transfer._received
            transfer._expected = transfer._received
            self._report_download()

    def _add_info(self, count: int) -> None:
        with self._lock:
            self._info_done += count
            if self._info_total is not None:
                self._info_total = max(self._info_total, self._info_done)
            self._report_info()

    def _report_download(self) -> None:
        self._report_numbers(DownloadStage.DOWNLOADING, self._done, self._total)

    def _report_info(self) -> None:
        self._report_numbers(
            DownloadStage.FETCHING_GAME_INFO, self._info_done, self._info_total,
        )

    def _report_numbers(
        self, stage: DownloadStage, done: int, total: int | None,
    ) -> None:
        if stage == self._last_stage and self._clock() - self._last_sent < MIN_INTERVAL:
            return
        self._send(DownloadProgress(stage, done, total))

    def _send(self, report: DownloadProgress) -> None:
        self._last_stage = report.stage
        self._last_sent = self._clock()
        try:
            self._callback(report)
        except Exception:
            if not self._callback_failed:
                self._callback_failed = True
                logger.warning("Progress callback failed", exc_info=True)
