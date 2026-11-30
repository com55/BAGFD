"""Download sizing and cache-first Japan pack selection — no network required."""
import copy
import hashlib
import io
import zipfile
import zlib

import pytest

import bagfd.client
import bagfd.downloader
from bagfd import BlueArchiveGameFilesDownloader
from bagfd.database import get_table_name, save_game_files, update_version
from bagfd.enums import VerifyMethod

GLOBAL, JAPAN = "global-android", "japan-android"


def _zip(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buffer.getvalue()


class _Response:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield self.data


class Env:
    def __init__(self, root, monkeypatch):
        self.client = BlueArchiveGameFilesDownloader(data_dir=root)
        self.server = {}
        self.requested = []
        for target in (GLOBAL, JAPAN):
            update_version(self.client.db_path, target, "1.0.0")

        def get(url, stream=True):
            self.requested.append(url)
            return _Response(self.server[url])

        monkeypatch.setattr(self.client.session, "get", get)

    def publish_global(self, files):
        rows = []
        for path, data in files.items():
            url = "https://cdn/" + path
            self.server[url] = data
            rows.append((path, url, "md5", hashlib.md5(data).hexdigest(), len(data), None))
        save_game_files(self.client.db_path, get_table_name(GLOBAL), rows)

    def publish_japan(self, packs):
        rows = []
        for pack, members in packs.items():
            data = _zip(members)
            url = "https://jp/" + pack
            self.server[url] = data
            rows.append((pack, url, "crc32", str(zlib.crc32(data)), len(data), sorted(members)))
        save_game_files(self.client.db_path, get_table_name(JAPAN), rows)

    def cache_zip(self, pack, data=None):
        path = self.client.zip_cache / JAPAN / pack
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.server["https://jp/" + pack] if data is None else data)
        return path

    def requested_bytes(self):
        return sum(len(self.server[url]) for url in self.requested)


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


A = b"a" * 100
PACKS = {"Small.zip": {"a.bundle": A}, "Big.zip": {"a.bundle": A, "b.bundle": b"b" * 5000}}


@pytest.fixture
def two_packs(env):
    env.publish_japan(PACKS)
    return env


class TestPackSelection:
    def test_uncached_picks_smallest(self, two_packs):
        env = two_packs
        env.client.get_latest_files(env.client.query("a.bundle", JAPAN))
        assert env.requested == ["https://jp/Small.zip"]

    def test_cached_larger_pack_is_used(self, two_packs):
        env = two_packs
        env.cache_zip("Big.zip")
        paths = env.client.get_latest_files(env.client.query("a.bundle", JAPAN))
        assert env.requested == []
        assert [p.read_bytes() for p in paths] == [A]

    def test_cached_pack_is_used_for_patterns(self, two_packs):
        env = two_packs
        env.cache_zip("Big.zip")
        env.client.get_latest_files("a.bundle", JAPAN)
        assert env.requested == []

    def test_wrong_size_zip_is_not_cached(self, two_packs):
        env = two_packs
        env.cache_zip("Big.zip", b"short")
        env.client.get_latest_files(env.client.query("a.bundle", JAPAN))
        assert env.requested == ["https://jp/Small.zip"]

    @pytest.mark.parametrize("verify, damage", [
        ("size", "garbage"), ("none", "garbage"), ("none", "truncated"),
    ])
    def test_bad_cached_pack_is_not_preferred_without_hash(self, two_packs, verify, damage):
        env = two_packs
        size = len(env.server["https://jp/Big.zip"])
        env.cache_zip("Big.zip", bytes(size) if damage == "garbage" else b"short")
        records = env.client.query("a.bundle", JAPAN)
        paths = env.client.get_latest_files(records, verify=verify)
        assert env.requested == ["https://jp/Small.zip"]
        assert [p.read_bytes() for p in paths] == [A]

    @pytest.mark.parametrize("sizes, expected", [
        ((9000, 100), "Second.zip"),  # both cached: the smaller one
        ((100, 100), "First.zip"),    # same size: the one saved first
    ])
    def test_among_cached_packs(self, env, sizes, expected):
        env.publish_japan({
            name: {"a.bundle": A, "pad.bundle": b"p" * size}
            for name, size in zip(("First.zip", "Second.zip"), sizes)
        })
        env.cache_zip("First.zip")
        env.cache_zip("Second.zip")
        records = env.client.query("a.bundle", JAPAN)
        assert list(env.client._group_japan(records, env.client.zip_cache / JAPAN)) == [expected]

    def test_escaping_pack_name_is_not_preferred(self, env):
        env.publish_japan({"Small.zip": {"a.bundle": A}})
        records = env.client.query("a.bundle", JAPAN)
        zips = env.client.zip_cache / JAPAN
        zips.mkdir(parents=True)
        outside = zips.parent / "outside.zip"
        outside.write_bytes(b"x")
        evil = copy.deepcopy(records[0])
        evil.pack.name, evil.pack.size = "../outside.zip", 1_000_000
        outside.write_bytes(bytes(1_000_000))
        assert list(env.client._group_japan([records[0], evil], zips)) == ["Small.zip"]

    def test_corrupt_same_size_cached_pack_is_downloaded_again(self, two_packs):
        env = two_packs
        env.cache_zip("Big.zip", bytes(len(env.server["https://jp/Big.zip"])))
        paths = env.client.get_latest_files(env.client.query("a.bundle", JAPAN))
        assert env.requested == ["https://jp/Big.zip"]
        assert [p.read_bytes() for p in paths] == [A]

    @pytest.mark.parametrize("method", ["download", "download_files"])
    def test_download_methods_use_cached_pack(self, two_packs, tmp_path, method):
        env = two_packs
        env.cache_zip("Big.zip")
        if method == "download":
            result = env.client.download("a.bundle", JAPAN, output_dir=tmp_path / "out")
        else:
            records = env.client.query("a.bundle", JAPAN)
            result = env.client.download_files(records, output_dir=tmp_path / "out")
        assert env.requested == []
        assert result.count == 1
