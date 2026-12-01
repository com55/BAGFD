"""
Unit tests for bagfd.progress — no network required.
"""
import itertools
import logging
import threading
import time
from pathlib import Path

import pytest

from bagfd import DownloadProgress
from bagfd.enums import DownloadStage
from bagfd.progress import MIN_INTERVAL, ProgressReporter

A, B, C = Path("a"), Path("b"), Path("c")
DOWNLOADING = DownloadStage.DOWNLOADING


class Recorder:
    """A reporter with a clock the test controls.

    ``step`` seconds pass at every clock reading; 0 freezes the clock.
    """

    def __init__(self, step=1.0):
        self.events = []
        self.now = 0.0
        self.step = step
        self.reporter = ProgressReporter(self.events.append, clock=self.clock)

    def clock(self):
        self.now += self.step
        return self.now

    def numbers(self, stage=DOWNLOADING):
        return [(e.bytes_done, e.bytes_total) for e in self.events if e.stage == stage]

    def stages(self):
        return [e.stage for e in self.events]


def test_public_names_have_stable_values():
    assert [s.value for s in DownloadStage] == [
        "checking_catalog", "fetching_game_info", "cleaning_cache",
        "verifying", "downloading", "extracting",
    ]
    assert DownloadProgress(DOWNLOADING) == DownloadProgress(DOWNLOADING, None, None)


def test_repeated_stage_is_sent_once():
    r = Recorder()
    r.reporter.stage(DownloadStage.CHECKING_CATALOG)
    r.reporter.stage(DownloadStage.CHECKING_CATALOG)
    assert r.events == [DownloadProgress(DownloadStage.CHECKING_CATALOG)]


def test_batch_reports_bytes_against_the_estimate():
    r = Recorder()
    r.reporter.expect({A: 10, B: 20})
    for dest, size in ((A, 10), (B, 20)):
        transfer = r.reporter.transfer(dest, size)
        transfer.add(size)
        transfer.done()
    r.reporter.finish_batch()
    assert r.numbers()[0] == (0, 30)
    assert r.numbers()[-1] == (30, 30)


def test_unpredicted_item_raises_the_total():
    r = Recorder()
    r.reporter.expect({A: 10})
    r.reporter.transfer(C, 5)
    assert r.numbers()[-1] == (0, 15)


def test_estimate_alone_sends_nothing():
    r = Recorder()
    r.reporter.expect({A: 10})
    assert r.events == []


def test_failure_drops_the_unreceived_part():
    r = Recorder()
    r.reporter.expect({A: 10, B: 20})
    a = r.reporter.transfer(A, 10)
    a.add(4)
    a.fail()
    b = r.reporter.transfer(B, 20)
    b.add(20)
    b.done()
    r.reporter.finish_batch()
    assert r.numbers()[-1] == (24, 24)


def test_extra_bytes_of_one_item_do_not_borrow_from_another():
    r = Recorder()
    r.reporter.expect({A: 10, B: 20})
    a, b = r.reporter.transfer(A, 10), r.reporter.transfer(B, 20)
    a.add(25)
    assert r.numbers()[-1] == (25, 45)
    b.add(20)
    a.done()
    b.done()
    r.reporter.finish_batch()
    assert r.numbers()[-1] == (45, 45)
    assert all(done <= total for done, total in r.numbers())


def test_short_item_lowers_the_total():
    r = Recorder()
    r.reporter.expect({A: 10})
    a = r.reporter.transfer(A, 10)
    a.add(6)
    a.done()
    assert r.numbers()[-1] == (6, 6)
    r.reporter.finish_batch()
    assert r.numbers()[-1] == (6, 6)


def test_item_that_never_starts_is_dropped_at_the_end():
    r = Recorder()
    r.reporter.expect({A: 10, B: 20})
    a = r.reporter.transfer(A, 10)
    a.add(10)
    a.done()
    r.reporter.finish_batch()
    assert r.numbers()[-1] == (10, 10)


def test_batch_without_a_transfer_sends_nothing():
    r = Recorder()
    r.reporter.expect({A: 10})
    r.reporter.finish_batch()
    assert r.events == []


def test_byte_only_events_are_throttled():
    r = Recorder(step=0.0)
    a = r.reporter.transfer(A, 1000)
    for _ in range(100):
        a.add(1)
    assert r.numbers() == [(0, 1000)]
    r.now += MIN_INTERVAL
    a.add(1)
    a.add(1)
    assert r.numbers() == [(0, 1000), (101, 1000)]
    a.done()
    r.reporter.finish_batch()
    assert r.numbers()[-1] == (102, 102)


def test_verifying_is_hidden_while_a_batch_downloads():
    r = Recorder()
    r.reporter.verifying()
    a = r.reporter.transfer(A, 1)
    r.reporter.verifying()
    a.done()
    r.reporter.verifying()
    assert DownloadStage.VERIFYING not in r.stages()[1:]
    r.reporter.finish_batch()
    r.reporter.verifying()
    assert r.stages()[0] == r.stages()[-1] == DownloadStage.VERIFYING


def test_raising_callback_is_logged_once_and_ignored(caplog):
    seen = []

    def callback(event):
        seen.append(event)
        raise RuntimeError("boom")

    reporter = ProgressReporter(callback, clock=itertools.count().__next__)
    with caplog.at_level(logging.WARNING, logger="bagfd.progress"):
        reporter.stage(DownloadStage.CHECKING_CATALOG)
        reporter.verifying()
        reporter.expect({A: 2})
        a = reporter.transfer(A, 2)
        a.add(1)
        a.fail()
        reporter.finish_batch()
        reporter.info_transfer(None)(3)
        reporter.finish_info()
    assert len([r for r in caplog.records if "Progress callback" in r.message]) == 1
    assert seen[-1] == DownloadProgress(DownloadStage.FETCHING_GAME_INFO, 3, None)
    assert len(seen) > 5


def test_calls_never_overlap_and_bytes_never_go_back():
    gate = threading.Lock()
    overlaps = []
    done = []
    totals = []

    def callback(event):
        if not gate.acquire(blocking=False):
            overlaps.append(event)
            return
        try:
            done.append(event.bytes_done)
            totals.append(event.bytes_total)
            time.sleep(0.001)
        finally:
            gate.release()

    # Every clock reading is a new second, so nothing is throttled away.
    ticks = itertools.count()
    reporter = ProgressReporter(callback, clock=lambda: float(next(ticks)))
    reporter.expect({Path(str(i)): 200 for i in range(8)})

    def work(index):
        transfer = reporter.transfer(Path(str(index)), 200)
        for _ in range(200):
            transfer.add(1)
        transfer.done()

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    reporter.finish_batch()
    assert not overlaps
    assert len(done) > 1500
    assert done == sorted(done)
    assert (done[-1], totals[-1]) == (1600, 1600)


def test_game_info_bytes():
    r = Recorder()
    r.reporter.info_transfer(100)(40)
    info = DownloadStage.FETCHING_GAME_INFO
    assert r.numbers(info)[-1] == (40, 100)
    add = r.reporter.info_transfer(None)  # another source restarts the count
    assert r.numbers(info)[-1] == (0, None)
    add(7)
    assert r.numbers(info)[-1] == (7, None)
    r.reporter.finish_info()
    assert r.numbers(info)[-1] == (7, None)
    r.reporter.info_transfer(5)(9)
    assert r.numbers(info)[-1] == (9, 9)


def test_finish_info_sends_even_when_throttled():
    r = Recorder(step=0.0)
    r.reporter.info_transfer(100)(40)
    r.reporter.finish_info()
    assert r.numbers(DownloadStage.FETCHING_GAME_INFO) == [(0, 100), (40, 100)]
