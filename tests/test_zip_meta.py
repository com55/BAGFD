"""
Japan zip-member metadata: warm calls verify extracted files, not whole zips.
No network: only the HTTP response is faked; zips and files are real.
"""
import io
import json
import zipfile
import zlib
from contextlib import contextmanager

import pytest

import bagfd.client
import bagfd.database
import bagfd.downloader
from bagfd import BlueArchiveGameFilesDownloader, ResourceUnavailableError
from bagfd.database import save_game_files, update_version
from bagfd.enums import VerifyMethod

TARGET = "japan-android"
PACK = "Pack_A.zip"
MEMBERS = {
    "Android/ch0001_a.bundle": b"A" * 5000,
    "Android/ch0001_b.bundle": b"B" * 3000,
    "Android/ch0002_c.bundle": b"C" * 2000,
}
WANTED = ["Android/ch0001_a.bundle", "Android/ch0001_b.bundle"]
PATTERN = "*ch0001*"


def _zip_bytes(members, compression=zipfile.ZIP_STORED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as zf:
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
        self.zip_path = self.client.zip_cache / TARGET / PACK
        self.meta_path = self.zip_path.with_name(PACK + ".meta.json")
        self.cache = self.client.data_dir / "download_cache" / TARGET
        self.server = {}
        self.downloads = []
        self.hashed = []
        update_version(self.client.db_path, TARGET, "1.0.0")
        self.publish(MEMBERS)

        def get(url, stream=True):
            self.downloads.append(url)
            return _Response(self.server[url])

        monkeypatch.setattr(self.client.session, "get", get)
        real = bagfd.downloader._hash_matches

        def spy(path, hash_type, hash_value):
            if path.suffix == ".zip":
                self.hashed.append(path.name)
            return real(path, hash_type, hash_value)

        for module in (bagfd.downloader, bagfd.database, bagfd.client):
            monkeypatch.setattr(module, "_hash_matches", spy, raising=False)

    def publish(self, members, compression=zipfile.ZIP_STORED):
        """Put a pack on the fake server and point the catalog at it."""
        data = _zip_bytes(members, compression)
        url = "https://jp/" + PACK
        self.server[url] = data
        crc = str(zlib.crc32(data))
        row = (PACK, url, "crc32", crc, len(data), json.dumps(sorted(members)))
        save_game_files(self.client.db_path, "japan_android", [row])
        self.pack_crc = crc
        return data

    def get(self, **kwargs):
        self.hashed.clear()
        self.downloads.clear()
        return self.client.get_latest_files(PATTERN, TARGET, **kwargs)

    def file(self, name):
        return self.cache / name


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def _contents(env, paths):
    return {p.relative_to(env.cache).as_posix(): p.read_bytes() for p in paths}


EXPECTED = {name: MEMBERS[name] for name in WANTED}


class TestMetadataCreation:
    def test_written_after_verified_download_and_lists_all_members(self, env):
        paths = env.get()

        assert _contents(env, paths) == EXPECTED
        meta = json.loads(env.meta_path.read_text())
        assert meta["hash_value"] == env.pack_crc
        assert meta["zip_size"] == env.zip_path.stat().st_size
        assert meta["members"] == {
            name: [len(data), zlib.crc32(data)] for name, data in MEMBERS.items()
        }
        assert env.hashed == [PACK]

    def test_existing_cache_without_metadata_is_hashed_once(self, env):
        env.get()
        env.meta_path.unlink()

        env.get()
        assert env.hashed == [PACK]
        assert env.downloads == []
        assert env.meta_path.exists()

    def test_not_written_when_downloaded_zip_does_not_match_catalog(self, env):
        env.server["https://jp/" + PACK] = _zip_bytes({**MEMBERS, "extra": b"x"})

        env.get()

        assert not env.meta_path.exists()

    @pytest.mark.parametrize("verify", [VerifyMethod.SIZE, VerifyMethod.NONE])
    def test_not_written_without_hash_verification(self, env, verify):
        env.get(verify=verify)

        assert not env.meta_path.exists()
        assert env.hashed == []


class TestWarmCall:
    def test_does_not_hash_or_download_the_zip(self, env):
        first = env.get()

        second = env.get()

        assert second == first
        assert env.hashed == []
        assert env.downloads == []

    @pytest.mark.parametrize("damage", [b"X" * 5000, b"short", None])
    def test_hash_repairs_damaged_or_missing_file_without_hashing_zip(self, env, damage):
        env.get()
        target = env.file(WANTED[0])
        if damage is None:
            target.unlink()
        else:
            target.write_bytes(damage)

        paths = env.get()

        assert _contents(env, paths) == EXPECTED
        assert env.hashed == []
        assert env.downloads == []

    def test_size_checks_only_the_size(self, env):
        env.get()
        env.file(WANTED[0]).write_bytes(b"X" * 5000)
        env.file(WANTED[1]).write_bytes(b"short")

        env.get(verify=VerifyMethod.SIZE)

        assert env.file(WANTED[0]).read_bytes() == b"X" * 5000
        assert env.file(WANTED[1]).read_bytes() == MEMBERS[WANTED[1]]

    def test_none_accepts_any_existing_file(self, env):
        env.get()
        env.file(WANTED[0]).write_bytes(b"anything")

        env.get(verify=VerifyMethod.NONE)

        assert env.file(WANTED[0]).read_bytes() == b"anything"

    def test_other_cache_dir_extracts_without_hashing_zip(self, env, tmp_path):
        env.get()

        paths = env.get(cache_dir=tmp_path / "job")

        root = tmp_path / "job" / TARGET
        assert {p.relative_to(root).as_posix(): p.read_bytes() for p in paths} == EXPECTED
        assert env.hashed == []
        assert env.downloads == []


class TestMetadataNotTrusted:
    def test_changed_pack_hash_ignores_old_metadata(self, env):
        env.get()
        updated = {**MEMBERS, "Android/ch0002_c.bundle": b"D" * 2000}
        env.publish(updated)

        env.get()

        assert env.downloads == ["https://jp/" + PACK]
        assert json.loads(env.meta_path.read_text())["hash_value"] == env.pack_crc

    def test_changed_zip_size_falls_back_to_zip_check(self, env):
        env.get()
        env.zip_path.write_bytes(b"truncated")

        paths = env.get()

        assert PACK in env.hashed
        assert env.downloads == ["https://jp/" + PACK]
        assert _contents(env, paths) == EXPECTED

    def test_missing_zip_is_downloaded_again(self, env):
        env.get()
        env.zip_path.unlink()

        env.get()

        assert env.downloads == ["https://jp/" + PACK]

    @pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
    def test_corrupt_zip_of_same_size_is_downloaded_again(self, env, compression):
        good = env.publish(MEMBERS, compression)
        env.get()
        with zipfile.ZipFile(env.zip_path) as zf:
            info = zf.getinfo(WANTED[0])
            start = info.header_offset + 30 + len(info.filename)
        bad = bytearray(good)
        bad[start + 2 : start + 6] = b"\xff\xff\xff\xff"
        env.zip_path.write_bytes(bytes(bad))
        env.file(WANTED[0]).unlink()

        paths = env.get()

        assert env.downloads == ["https://jp/" + PACK]
        assert _contents(env, paths) == EXPECTED

    def test_damaged_file_is_not_returned_when_pack_cannot_be_recovered(self, env):
        env.get()
        env.zip_path.write_bytes(b"truncated")
        env.server.clear()
        for name in WANTED:
            env.file(name).write_bytes(b"damaged")
        env.zip_path.unlink()

        with pytest.raises(ResourceUnavailableError):
            env.get()

    def test_same_size_replacement_zip_is_not_extracted_with_old_metadata(self, env):
        env.get()
        other = _zip_bytes({name: b"Z" * len(data) for name, data in MEMBERS.items()})
        assert len(other) == env.zip_path.stat().st_size
        env.zip_path.write_bytes(other)
        env.file(WANTED[0]).unlink()

        paths = env.get()

        assert _contents(env, paths) == EXPECTED

    def test_rewriting_a_zip_removes_its_old_metadata(self, env):
        env.get()
        env.zip_path.unlink()
        env.server["https://jp/" + PACK] = _zip_bytes({**MEMBERS, "extra": b"x"})

        env.get(verify=VerifyMethod.SIZE)

        assert not env.meta_path.exists()

    def test_hash_mismatch_removes_old_metadata(self, env):
        env.get()
        env.zip_path.write_bytes(b"something else")
        pack = env.client.query(PATTERN, TARGET)[0].pack

        recorded = env.client._record_zip_metadata(
            {PACK: (pack, set(WANTED))}, env.zip_path.parent, workers=1,
        )

        assert recorded == set()
        assert not env.meta_path.exists()

    @pytest.mark.parametrize("text", [
        "not json", "[]", "{}", '{"members": 1}',
        '{"version": 1, "hash_type": "crc32", "hash_value": "0", "zip_size": 1, "members": {"a": 1}}',
    ])
    def test_unreadable_metadata_is_rebuilt(self, env, text):
        env.get()
        env.meta_path.write_text(text)

        env.get()

        assert env.hashed == [PACK]
        assert json.loads(env.meta_path.read_text())["hash_value"] == env.pack_crc

    def test_metadata_write_failure_does_not_fail_the_fetch(self, env, monkeypatch):
        env.meta_path.parent.mkdir(parents=True)
        env.meta_path.mkdir()

        paths = env.get()

        assert _contents(env, paths) == EXPECTED


def _break_member(env, name):
    """Corrupt one stored member without changing the ZIP's size."""
    data = bytearray(env.zip_path.read_bytes())
    with zipfile.ZipFile(env.zip_path) as zf:
        info = zf.getinfo(name)
    start = info.header_offset + 30 + len(info.filename)
    data[start : start + 4] = b"\xff\xff\xff\xff"
    env.zip_path.write_bytes(bytes(data))


class TestUnrecoverableZip:
    """A same-size corrupt zip must be replaced even when verify skips hashing."""

    def test_size_downloads_the_pack_again(self, env):
        env.get()
        _break_member(env, WANTED[0])
        env.file(WANTED[0]).write_bytes(b"short")

        paths = env.get(verify=VerifyMethod.SIZE)

        assert env.downloads == ["https://jp/" + PACK]
        assert _contents(env, paths) == EXPECTED

    def test_none_downloads_the_pack_again(self, env):
        env.get()
        _break_member(env, WANTED[0])
        env.file(WANTED[0]).unlink()

        paths = env.get(verify=VerifyMethod.NONE)

        assert env.downloads == ["https://jp/" + PACK]
        assert _contents(env, paths) == EXPECTED

    def test_failed_download_leaves_no_damaged_file_or_broken_zip(self, env):
        env.get()
        _break_member(env, WANTED[0])
        for name in WANTED:
            env.file(name).write_bytes(b"short")
        env.server.clear()

        with pytest.raises(ResourceUnavailableError):
            env.get(verify=VerifyMethod.SIZE)

        assert not any(env.file(name).exists() for name in WANTED)
        assert not env.zip_path.exists()
        assert not env.meta_path.exists()


class TestZipRemovedConcurrently:
    """Prune or clean() in another process may delete a zip at any moment."""

    def test_removed_before_the_lock_is_taken(self, env, monkeypatch):
        env.get()
        env.meta_path.unlink()
        real = env.client._file_locks.lock
        taken = []

        @contextmanager
        def lock(path):
            if path == env.zip_path:
                taken.append(path)
                # 1st: look for metadata. 2nd: hash the pack.
                if len(taken) == 2:
                    env.zip_path.unlink()
            with real(path):
                yield

        monkeypatch.setattr(env.client._file_locks, "lock", lock)

        paths = env.get()

        assert env.downloads == ["https://jp/" + PACK]
        assert _contents(env, paths) == EXPECTED

    def test_removed_while_being_hashed(self, env, monkeypatch):
        env.get()
        env.meta_path.unlink()
        real = bagfd.client._hash_matches
        calls = []

        def vanishing(path, hash_type, hash_value):
            calls.append(path)
            if len(calls) == 1:
                path.unlink()
            return real(path, hash_type, hash_value)

        monkeypatch.setattr(bagfd.client, "_hash_matches", vanishing)

        paths = env.get()

        assert env.downloads == ["https://jp/" + PACK]
        assert _contents(env, paths) == EXPECTED


class TestPrune:
    def test_keeps_zip_and_metadata_without_hashing(self, env):
        env.get()
        env.hashed.clear()

        env.client._prune_stale_cache(TARGET)

        assert env.zip_path.exists()
        assert env.meta_path.exists()
        assert env.hashed == []

    def test_removes_metadata_with_stale_zip(self, env):
        env.get()
        env.publish({**MEMBERS, "Android/new.bundle": b"n"})

        env.client._prune_stale_cache(TARGET)

        assert not env.zip_path.exists()
        assert not env.meta_path.exists()

    def test_removes_orphan_metadata(self, env):
        env.get()
        env.zip_path.unlink()

        env.client._prune_stale_cache(TARGET)

        assert not env.meta_path.exists()

    def test_zip_without_metadata_is_still_hash_checked(self, env):
        env.get()
        env.meta_path.unlink()
        env.hashed.clear()

        env.client._prune_stale_cache(TARGET)

        assert env.zip_path.exists()
        assert env.hashed == [PACK]


class TestDownloadUnchanged:
    def test_download_still_hash_checks_the_zip(self, env, tmp_path):
        env.get()
        env.hashed.clear()

        env.client.download(PATTERN, TARGET, output_dir=tmp_path / "out")

        assert env.hashed == [PACK]
