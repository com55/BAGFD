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


FILES = {"Android/a.bundle": b"a" * 100, "Android/b.bundle": b"b" * 250}


def _cached_global(env, path):
    return env.client.data_dir / "download_cache" / GLOBAL / path


def _check_parity(env, records, **kwargs):
    """The reported size equals the bytes a following fetch requests."""
    size = env.client.get_download_size(records, **kwargs)
    env.requested.clear()
    env.client.get_latest_files(records, **kwargs)
    assert size == env.requested_bytes()
    return size


class TestGlobalSize:
    @pytest.fixture
    def records(self, env):
        env.publish_global(FILES)
        return env.client.query("*", GLOBAL)

    def test_nothing_cached(self, env, records):
        assert _check_parity(env, records) == 350

    def test_all_cached_is_zero(self, env, records):
        env.client.get_latest_files(records)
        assert _check_parity(env, records) == 0

    def test_partly_cached_counts_the_rest(self, env, records):
        env.client.get_latest_files(records[:1])
        assert _check_parity(env, records) == 250

    def test_wrong_size_file_counts(self, env, records):
        env.client.get_latest_files(records)
        _cached_global(env, "Android/a.bundle").write_bytes(b"x")
        assert _check_parity(env, records) == 100

    def test_verify_none_as_string_accepts_existing_file(self, env, records):
        env.client.get_latest_files(records)
        _cached_global(env, "Android/a.bundle").write_bytes(b"x")
        assert _check_parity(env, records, verify="none") == 0

    def test_sizing_does_not_hash_cached_files(self, env, records, monkeypatch):
        env.client.get_latest_files(records)
        monkeypatch.setattr(bagfd.downloader, "_hash_matches",
                            lambda *a: pytest.fail("hashed"))
        assert env.client.get_download_size(records) == 0

    def test_duplicate_record_counted_once(self, env, records):
        assert env.client.get_download_size(records + records) == 350

    def test_custom_cache_dir(self, env, records, tmp_path):
        cache = tmp_path / "mine"
        env.client.get_latest_files(records, cache_dir=cache)
        assert env.client.get_download_size(records, cache_dir=cache) == 0
        assert env.client.get_download_size(records) == 350

    def test_cache_dir_reaches_catalog_refresh(self, env, records, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(env.client, "_ensure_fresh",
                            lambda target, cache_dir=None, **_: calls.append((target, cache_dir)))
        env.client.get_download_size(records, cache_dir=tmp_path / "mine")
        assert calls == [(GLOBAL, tmp_path / "mine")]

    def test_creates_no_cache_directories(self, env, records):
        env.client.get_download_size(records)
        assert env.requested == []
        assert not (env.client.data_dir / "download_cache").exists()
        assert not env.client.zip_cache.exists()


class TestJapanSize:
    def test_two_packs_each_counted(self, two_packs):
        env = two_packs
        records = env.client.query(["a.bundle", "b.bundle"], JAPAN)
        # Small.zip serves a.bundle; b.bundle only exists in Big.zip.
        expected = sum(len(env.server["https://jp/" + p]) for p in PACKS)
        assert _check_parity(env, records) == expected

    def test_one_pack_with_two_files(self, env):
        env.publish_japan({"Big.zip": PACKS["Big.zip"]})
        records = env.client.query("*", JAPAN)
        assert _check_parity(env, records) == len(env.server["https://jp/Big.zip"])

    def test_cached_larger_pack_is_zero(self, two_packs):
        env = two_packs
        env.cache_zip("Big.zip")
        assert _check_parity(env, env.client.query("a.bundle", JAPAN)) == 0

    def test_extracted_files_without_zip_count(self, two_packs):
        env = two_packs
        records = env.client.query("a.bundle", JAPAN)
        env.client.get_latest_files(records)
        (env.client.zip_cache / JAPAN / "Small.zip").unlink()
        assert _check_parity(env, records) == len(env.server["https://jp/Small.zip"])

    def test_partly_cached_counts_the_rest(self, env):
        env.publish_japan({"One.zip": {"a.bundle": A}, "Two.zip": {"b.bundle": b"b" * 700}})
        records = env.client.query("*", JAPAN)
        env.cache_zip("One.zip")
        assert _check_parity(env, records) == len(env.server["https://jp/Two.zip"])

    def test_verify_decides_whether_a_changed_zip_counts(self, env):
        env.publish_japan({"Small.zip": {"a.bundle": A}})
        records = env.client.query("a.bundle", JAPAN)
        # A readable zip whose size differs from the catalog.
        env.cache_zip("Small.zip", _zip({"a.bundle": A, "extra": b"e"}))
        assert env.client.get_download_size(records) == len(env.server["https://jp/Small.zip"])
        assert _check_parity(env, records, verify="none") == 0

    def test_sizing_does_not_hash_or_open_zips(self, two_packs, monkeypatch):
        env = two_packs
        records = env.client.query(["a.bundle", "b.bundle"], JAPAN)
        env.client.get_latest_files(records)

        def fail(*args, **kwargs):
            raise AssertionError("sizing must not hash or open zips")

        monkeypatch.setattr(bagfd.downloader, "_hash_matches", fail)
        monkeypatch.setattr(bagfd.client, "_hash_matches", fail)
        monkeypatch.setattr(zipfile, "ZipFile", fail)
        assert env.client.get_download_size(records) == 0

    def test_stale_record_uses_current_pack(self, env):
        env.publish_japan({"Old.zip": {"a.bundle": A}})
        records = env.client.query("a.bundle", JAPAN)
        env.publish_japan({"New.zip": {"a.bundle": A, "c.bundle": b"c" * 900}})
        assert _check_parity(env, records) == len(env.server["https://jp/New.zip"])


class TestSizeArguments:
    def test_empty_list_skips_the_catalog(self, env, monkeypatch):
        monkeypatch.setattr(env.client, "_ensure_fresh", lambda *a, **k: pytest.fail("checked"))
        assert env.client.get_download_size([]) == 0

    @pytest.mark.parametrize("bad", ["a.bundle", ["a.bundle"], ("a",)])
    def test_non_records_raise_type_error(self, env, bad):
        with pytest.raises(TypeError):
            env.client.get_download_size(bad)

    def test_mixed_targets_raise(self, env):
        env.publish_global(FILES)
        env.publish_japan(PACKS)
        mixed = env.client.query("*", GLOBAL) + env.client.query("*", JAPAN)
        with pytest.raises(ValueError, match="one target"):
            env.client.get_download_size(mixed)

    def test_global_record_without_path_raises(self, env):
        env.publish_global(FILES)
        record = env.client.query("a.bundle", GLOBAL)[0]
        record.path = None
        with pytest.raises(ValueError, match="catalog path"):
            env.client.get_download_size([record])

    def test_escaping_catalog_path_raises(self, env):
        env.publish_global({"../../escape.bundle": b"x"})
        records = env.client.query("escape.bundle", GLOBAL)
        with pytest.raises(ValueError, match="escapes cache directory"):
            env.client.get_download_size(records)

    def test_absent_record_is_skipped_with_warning(self, env, caplog):
        env.publish_global(FILES)
        records = env.client.query("a.bundle", GLOBAL)
        env.publish_global({"Android/b.bundle": b"b"})
        assert env.client.get_download_size(records) == 0
        assert "Skipped 1 FileInfo record" in caplog.text
