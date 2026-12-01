"""Progress reported by get_latest_files — no network required."""
import logging
import zipfile

import pytest
import requests

import bagfd.client
from bagfd import BlueArchiveGameFilesDownloader, ResourceUnavailableError
from bagfd.enums import DownloadStage, VerifyMethod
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
