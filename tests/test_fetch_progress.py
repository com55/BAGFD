"""Progress reported by get_latest_files — no network required."""
import itertools
import logging
import zipfile
from unittest.mock import MagicMock

import pytest
import requests

import bagfd.client
import bagfd.fetchers
from bagfd import BlueArchiveGameFilesDownloader, ResourceUnavailableError
from bagfd import yostar
from bagfd.database import init_database, set_cached_japan_api_url
from bagfd.enums import DownloadStage, VerifyMethod
from bagfd.fetchers import fetch_japan_servers
from bagfd.progress import ProgressReporter, Transfer

from test_download_size import A, FILES, GLOBAL, JAPAN, Env

CHECKING = DownloadStage.CHECKING_CATALOG
CLEANING = DownloadStage.CLEANING_CACHE
VERIFYING = DownloadStage.VERIFYING
DOWNLOADING = DownloadStage.DOWNLOADING
EXTRACTING = DownloadStage.EXTRACTING

JAPAN_PACKS = {
    "One.zip": {"a.bundle": A, "pad.bundle": b"p" * 900},
    "Two.zip": {"b.bundle": b"b" * 700},
}


class _Chunked:
    """Serves ``data`` in four chunks, or fails halfway when ``cut``."""

    def __init__(self, data, cut, served):
        self.data, self.cut, self.served = data, cut, served

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        step = max(1, len(self.data) // 4)
        for start in range(0, len(self.data), step):
            if self.cut and start >= len(self.data) // 2:
                raise requests.ConnectionError("cut")
            chunk = self.data[start:start + step]
            self.served.append(len(chunk))
            yield chunk


class ProgressEnv(Env):
    def __init__(self, root, monkeypatch):
        super().__init__(root, monkeypatch)
        self.cut = set()
        self.served = []
        self.events = []
        self.estimates = []

        def get(url, stream=True):
            self.requested.append(url)
            return _Chunked(self.server[url], url.rsplit("/", 1)[1] in self.cut,
                            self.served)

        monkeypatch.setattr(self.client.session, "get", get)
        real = ProgressReporter.expect

        def expect(reporter, predicted):
            self.estimates.append(sum(predicted.values()))
            real(reporter, predicted)

        monkeypatch.setattr(ProgressReporter, "expect", expect)

    def publish(self, target):
        if target == GLOBAL:
            self.publish_global(FILES)
        else:
            self.publish_japan(JAPAN_PACKS)
        return self.client.query("*.bundle", target)

    def fetch(self, what, target=None, **kwargs):
        """Fetch with a callback, starting from a clean record."""
        self.events.clear()
        self.served.clear()
        self.estimates.clear()
        return self.client.get_latest_files(
            what, target, on_progress=self.events.append, **kwargs)

    def stages(self):
        return [e.stage for e in self.events]

    def downloads(self):
        return [(e.bytes_done, e.bytes_total)
                for e in self.events if e.stage == DOWNLOADING]

    def assert_complete_download(self):
        total = sum(self.served)
        assert self.downloads()[-1] == (total, total)
        assert all(done <= whole for done, whole in self.downloads())


@pytest.fixture
def env(tmp_path, monkeypatch):
    return ProgressEnv(tmp_path, monkeypatch)


@pytest.mark.parametrize("target", [GLOBAL, JAPAN])
class TestBothServers:
    def test_empty_cache(self, env, target):
        env.publish(target)
        env.fetch("*.bundle", target)
        assert env.stages()[0] == CHECKING
        assert DOWNLOADING in env.stages()
        assert CLEANING not in env.stages()
        assert (EXTRACTING in env.stages()) == (target == JAPAN)
        assert sum(env.served) > 0
        env.assert_complete_download()

    def test_warm_cache_downloads_and_extracts_nothing(self, env, target):
        env.publish(target)
        env.fetch("*.bundle", target)
        env.fetch("*.bundle", target)
        assert env.stages()[0] == CHECKING
        assert DOWNLOADING not in env.stages()
        assert EXTRACTING not in env.stages()
        assert VERIFYING in env.stages()

    def test_first_estimate_matches_get_download_size(self, env, target):
        records = env.publish(target)
        first = [r for r in records if r.name in ("a.bundle",)]
        env.client.get_latest_files(first)
        expected = env.client.get_download_size(records)
        assert expected > 0
        env.fetch(records)
        assert env.downloads()[0] == (0, expected)
        env.assert_complete_download()

    def test_cut_download(self, env, target, tmp_path, monkeypatch):
        env.publish(target)
        env.cut = {"b.bundle"} if target == GLOBAL else {"Two.zip"}
        # The final report hides this: the total must drop when a file fails,
        # not only when the batch ends.
        failed = []
        real_fail = Transfer.fail
        monkeypatch.setattr(
            Transfer, "fail", lambda self: (failed.append(self), real_fail(self)))
        paths = env.fetch("*.bundle", target)
        assert len(failed) == 1
        env.assert_complete_download()
        plain = env.client.get_latest_files(
            "*.bundle", target, cache_dir=tmp_path / "plain")
        assert [p.name for p in paths] == [p.name for p in plain]
        assert paths and "b.bundle" not in [p.name for p in paths]

    def test_every_download_failing(self, env, target):
        env.publish(target)
        env.cut = (
            {"a.bundle", "b.bundle"} if target == GLOBAL else set(JAPAN_PACKS))
        with pytest.raises(ResourceUnavailableError):
            env.client.get_latest_files("*.bundle", target)
        with pytest.raises(ResourceUnavailableError):
            env.fetch("*.bundle", target)
        env.assert_complete_download()

    @pytest.mark.parametrize("cached", [False, True])
    def test_cleaning_is_reported_only_with_cached_files(
        self, env, target, cached, monkeypatch,
    ):
        env.publish(target)
        if cached:
            env.client.get_latest_files("*.bundle", target)
        name = "fetch_global" if target == GLOBAL else "fetch_japan_servers"
        result = True if target == GLOBAL else {target: True}
        monkeypatch.setattr(bagfd.client, name, lambda *a, **k: result)
        env.fetch("*.bundle", target)
        assert (CLEANING in env.stages()) == cached
        if cached:
            assert env.stages().index(CHECKING) < env.stages().index(CLEANING)

    def test_raising_callback_changes_nothing(self, env, target, caplog):
        env.publish(target)

        def callback(event):
            raise RuntimeError("boom")

        with caplog.at_level(logging.WARNING):
            paths = env.client.get_latest_files(
                "*.bundle", target, on_progress=callback)
        assert sorted(p.name for p in paths) == (
            ["a.bundle", "b.bundle"] if target == GLOBAL
            else ["a.bundle", "b.bundle", "pad.bundle"])
        assert len([r for r in caplog.records if "Progress callback" in r.message]) == 1
        assert "Failed" not in caplog.text

    def test_no_callback_does_no_progress_work(self, env, target, monkeypatch):
        env.publish(target)

        def fail(*args, **kwargs):
            raise AssertionError("progress work without a callback")

        monkeypatch.setattr(bagfd.client, "ProgressReporter", fail)
        monkeypatch.setattr(BlueArchiveGameFilesDownloader, "_pending_downloads", fail)
        monkeypatch.setattr(BlueArchiveGameFilesDownloader, "_has_cached_files", fail)
        assert env.client.get_latest_files("*.bundle", target)


class TestEstimateCorrections:
    def test_corrupt_same_size_file_raises_the_total(self, env):
        records = env.publish(GLOBAL)
        paths = env.client.get_latest_files(records)
        bad = next(p for p in paths if p.name == "a.bundle")
        bad.write_bytes(bytes(bad.stat().st_size))
        env.fetch(records)
        assert env.estimates == [0]
        assert VERIFYING in env.stages()
        assert env.stages().index(VERIFYING) < env.stages().index(DOWNLOADING)
        assert sum(env.served) == len(A)
        env.assert_complete_download()

    def test_pack_that_cannot_restore_a_member_raises_the_total(self, env):
        env.publish_japan({"One.zip": {"a.bundle": A}})
        paths = env.client.get_latest_files("a.bundle", JAPAN)
        zip_path = env.client.zip_cache / JAPAN / "One.zip"
        data = bytearray(zip_path.read_bytes())
        with zipfile.ZipFile(zip_path) as zf:
            info = zf.getinfo("a.bundle")
        start = info.header_offset + 30 + len(info.filename)
        data[start:start + 4] = b"\xff\xff\xff\xff"
        zip_path.write_bytes(bytes(data))
        paths[0].unlink()

        paths = env.fetch("a.bundle", JAPAN, verify=VerifyMethod.SIZE)

        assert env.estimates == [0]
        assert [p.read_bytes() for p in paths] == [A]
        assert sum(env.served) == len(env.server["https://jp/One.zip"])
        env.assert_complete_download()
        stages = env.stages()
        assert stages.index(EXTRACTING) < stages.index(DOWNLOADING)
        assert stages[-1] == EXTRACTING

    def test_extraction_without_metadata_is_reported(self, env):
        env.publish_japan({"One.zip": {"a.bundle": A}})
        env.cache_zip("One.zip")
        env.fetch("a.bundle", JAPAN, verify=VerifyMethod.SIZE)
        assert EXTRACTING in env.stages()
        assert DOWNLOADING not in env.stages()

    def test_downloaded_pack_is_verified_afterwards(self, env):
        env.publish_japan({"One.zip": {"a.bundle": A}})
        env.fetch("a.bundle", JAPAN)
        stages = env.stages()
        assert VERIFYING in stages[stages.index(DOWNLOADING):]


# ---------------------------------------------------------------------------
# Japan game info: the download that finds the catalog's address
# ---------------------------------------------------------------------------

INFO = DownloadStage.FETCHING_GAME_INFO
ASSET = b"x" * 240
BASE_CONFIG = {
    "game_latest_version": "1.75.0",
    "game_latest_file_path": "prod/Game-1.75.479435-game.zip",
}


def _reply(json_data=None, chunks=None, text=None):
    response = MagicMock()
    if json_data is not None:
        response.json.return_value = json_data
    if chunks is not None:
        response.iter_content.side_effect = lambda chunk_size: chunks()
    if text is not None:
        response.text = text
    return response


def _slices(data, cut=False):
    def chunks():
        for start in range(0, len(data), 60):
            if cut and start >= 180:
                raise requests.ConnectionError("cut")
            yield data[start:start + 60]
    return chunks


class _YostarSession:
    """Fake launcher; also answers the XAPK fallback and the catalog API."""

    def __init__(self, size="240", cut=False):
        self.size, self.cut = size, cut
        self.log = []  # URLs in order, with progress reports mixed in

    def get(self, url, *args, **kwargs):
        self.log.append(url)
        if url.endswith("/api/launcher/game/config"):
            return _reply({"code": 200, "data": BASE_CONFIG})
        if "download/cdn" in url:
            return _reply({"code": 200, "data": {"primary_cdn": "https://cdn/"}})
        if "/api/launcher/game/config/json" in url:
            return _reply({"code": 200, "data": {"url": "https://cdn/list.json"}})
        if url == "https://cdn/list.json":
            entry = {"path": "x/resources.assets"}
            if self.size is not None:
                entry["size"] = self.size
            return _reply({"source": "pkg/", "file": [entry]})
        if url == "https://cdn/pkg/x/resources.assets":
            return _reply(chunks=_slices(ASSET, self.cut))
        if url == yostar.PUREAPK_JAPAN_URL:
            return _reply(text="1.75.1 XAPKJ..https://apk.example.com/game.xapk")
        if url.startswith("https://apk.example.com/"):
            return _reply(chunks=_slices(b"y" * 120))
        if url == "https://api.example/info":
            raise requests.ConnectionError("stop after the address")
        raise AssertionError(f"unexpected GET {url}")


@pytest.fixture
def launcher(monkeypatch):
    monkeypatch.setattr(
        yostar, "_extract_game_main_from_file", lambda f: "https://api.example/info")
    monkeypatch.setattr(
        bagfd.fetchers, "_extract_japan_api_url",
        lambda *a: "https://api.example/info")


def _stepping_reporter(events):
    return ProgressReporter(events.append, clock=itertools.count().__next__)


def _info(events):
    return [(e.bytes_done, e.bytes_total) for e in events if e.stage == INFO]


@pytest.mark.parametrize("size, total", [
    ("240", 240), ("100", 240), (None, None), ("abc", None), ("0", None),
])
def test_game_info_bytes_from_the_launcher(tmp_path, launcher, size, total):
    events = []
    yostar.resolve_japan_server_info_url(
        _YostarSession(size), temp_dir=tmp_path,
        progress=_stepping_reporter(events))
    assert _info(events)[-1] == (240, total)
    first_total = None if total is None else int(size)
    assert _info(events)[0] == (0, first_total)
    assert [done for done, _ in _info(events)] == sorted(d for d, _ in _info(events))


def test_game_info_restarts_with_the_fallback(tmp_path, launcher):
    events = []
    yostar.resolve_japan_server_info_url(
        _YostarSession(cut=True), temp_dir=tmp_path,
        progress=_stepping_reporter(events))
    numbers = _info(events)
    assert (180, 240) in numbers
    restart = numbers.index((0, None))
    assert numbers[restart - 1] == (180, 240)
    assert numbers[-1] == (120, None)


@pytest.mark.parametrize("cached", [None, ("1.0.0", "https://old.example/info")],
                         ids=["first-run", "version-changed"])
def test_japan_fetch_reports_game_info_then_catalog(tmp_path, launcher, cached):
    db = tmp_path / "catalog.db"
    init_database(db)
    if cached:
        set_cached_japan_api_url(db, *cached)
    session = _YostarSession()
    events = []

    def record(report):
        events.append(report)
        session.log.append(report.stage)

    reporter = ProgressReporter(record, clock=itertools.count().__next__)
    reporter.stage(CHECKING)
    with pytest.raises(ResourceUnavailableError):
        fetch_japan_servers(
            session, db, requested_targets=["japan-android"],
            temp_dir=tmp_path / "tmp", progress=reporter)
    assert _info(events)[-1] == (240, 240)
    before_catalog = session.log[:session.log.index("https://api.example/info")]
    assert before_catalog[-1] == CHECKING
    assert INFO in before_catalog


@pytest.mark.parametrize("with_callback", [True, False])
def test_client_hands_the_reporter_to_the_japan_fetch(
    env, monkeypatch, with_callback,
):
    env.publish(JAPAN)
    seen = []

    def fake_fetch(*args, **kwargs):
        seen.append(kwargs)
        return {JAPAN: False}

    monkeypatch.setattr(bagfd.client, "fetch_japan_servers", fake_fetch)
    callback = env.events.append if with_callback else None
    env.client.get_latest_files("a.bundle", JAPAN, on_progress=callback)
    assert ("progress" in seen[0]) == with_callback
    if with_callback:
        assert isinstance(seen[0]["progress"], ProgressReporter)
