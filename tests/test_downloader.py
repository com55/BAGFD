"""
Unit tests for bagfd.downloader — no network required.
"""
import contextlib
import hashlib
import io
import threading
import time
import zipfile
import zlib
from concurrent.futures import ProcessPoolExecutor

import pytest
import requests

import bagfd.client
from bagfd import BlueArchiveGameFilesDownloader
from bagfd.database import (
    clear_cache_for_platform,
    get_table_name,
    prune_stale_cache,
    save_game_files,
    update_version,
)
from bagfd.downloader import (
    DownloadItem,
    PathLockManager,
    _hash_matches,
    _is_valid_cache,
    download_files,
)
from bagfd.enums import VerifyMethod


def _proc_lock_worker(args):
    """Acquire the path lock in a separate process and record the held window.

    Must be module-level so it is picklable for ProcessPoolExecutor.
    """
    lock_dir, target, hold = args
    mgr = PathLockManager(lock_dir, timeout=30)
    # Wall-clock time.time() is comparable across processes; monotonic is not.
    with mgr.lock(target):
        start = time.time()
        time.sleep(hold)
        return (start, time.time())


class TestHashMatches:
    def test_md5_match(self, tmp_path):
        f = tmp_path / "a.bin"
        f.write_bytes(b"hello")
        assert _hash_matches(f, "md5", hashlib.md5(b"hello").hexdigest())

    def test_md5_case_insensitive(self, tmp_path):
        f = tmp_path / "a.bin"
        f.write_bytes(b"hello")
        assert _hash_matches(f, "MD5", hashlib.md5(b"hello").hexdigest().upper())

    def test_md5_mismatch(self, tmp_path):
        f = tmp_path / "a.bin"
        f.write_bytes(b"hello")
        assert not _hash_matches(f, "md5", "deadbeef")

    def test_crc32_match_unsigned(self, tmp_path):
        f = tmp_path / "a.bin"
        f.write_bytes(b"hello")
        assert _hash_matches(f, "crc32", str(zlib.crc32(b"hello") & 0xFFFFFFFF))

    def test_crc32_match_signed(self, tmp_path):
        f = tmp_path / "a.bin"
        f.write_bytes(b"hello")
        signed = (zlib.crc32(b"hello") & 0xFFFFFFFF) - 2**32
        assert _hash_matches(f, "crc32", str(signed))

    def test_unknown_hash_type(self, tmp_path):
        f = tmp_path / "a.bin"
        f.write_bytes(b"hello")
        assert not _hash_matches(f, "sha256", "whatever")


class TestIsValidCache:
    def _item(self, tmp_path, data=b"hello"):
        f = tmp_path / "a.bin"
        f.write_bytes(data)
        return DownloadItem(
            url="http://x", dest=f, size=len(data),
            hash_type="md5", hash_value=hashlib.md5(data).hexdigest(),
        )

    def test_missing_file_never_valid(self, tmp_path):
        item = DownloadItem(url="http://x", dest=tmp_path / "missing", size=1)
        assert not _is_valid_cache(item, VerifyMethod.NONE)

    def test_none_reuses_if_exists(self, tmp_path):
        assert _is_valid_cache(self._item(tmp_path), VerifyMethod.NONE)

    def test_size_match(self, tmp_path):
        assert _is_valid_cache(self._item(tmp_path), VerifyMethod.SIZE)

    def test_size_mismatch(self, tmp_path):
        item = self._item(tmp_path)
        item.size = 999
        assert not _is_valid_cache(item, VerifyMethod.SIZE)

    def test_hash_match(self, tmp_path):
        assert _is_valid_cache(self._item(tmp_path), VerifyMethod.HASH)

    def test_hash_mismatch(self, tmp_path):
        item = self._item(tmp_path)
        item.hash_value = "deadbeef"
        assert not _is_valid_cache(item, VerifyMethod.HASH)

    def test_hash_falls_back_to_size_when_no_hash(self, tmp_path):
        item = self._item(tmp_path)
        item.hash_type = None
        item.hash_value = None
        assert _is_valid_cache(item, VerifyMethod.HASH)  # size still matches


class TestPathLockManager:
    """The lock must serialize access to one path — across threads and processes.

    WinError 32 is a Windows-only symptom and can't be reproduced on Linux, so
    these tests instead verify the mechanism the fix relies on: that only one
    holder is ever inside the critical section for a given path at a time.
    """

    def test_serializes_threads_on_same_path(self, tmp_path):
        mgr = PathLockManager(tmp_path / "locks")
        target = tmp_path / "cache" / "pack.zip"
        state = {"current": 0, "max": 0}

        def worker():
            with mgr.lock(target):
                state["current"] += 1
                state["max"] = max(state["max"], state["current"])
                time.sleep(0.05)
                state["current"] -= 1

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert state["max"] == 1

    def test_different_paths_run_concurrently(self, tmp_path):
        """Distinct paths must not block each other (the lock is per-path)."""
        mgr = PathLockManager(tmp_path / "locks")
        state = {"current": 0, "max": 0}
        guard = threading.Lock()

        def worker(i):
            with mgr.lock(tmp_path / f"pack_{i}.zip"):
                with guard:
                    state["current"] += 1
                    state["max"] = max(state["max"], state["current"])
                time.sleep(0.1)
                with guard:
                    state["current"] -= 1

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert state["max"] > 1

    def test_serializes_separate_processes_on_same_path(self, tmp_path):
        lock_dir = str(tmp_path / "locks")
        target = str(tmp_path / "cache" / "pack.zip")
        hold = 0.3
        args = [(lock_dir, target, hold)] * 2
        with ProcessPoolExecutor(max_workers=2) as ex:
            windows = list(ex.map(_proc_lock_worker, args))

        windows.sort()
        # Disjoint held windows: the second process started only after the first
        # released. A tiny tolerance absorbs wall-clock jitter between procs.
        assert windows[1][0] >= windows[0][1] - 0.01


class TestInvalidationSkipsInUseFiles:
    """clear_cache_for_platform must not delete a file another holder is using."""

    def test_skips_locked_file_keeps_it(self, tmp_path):
        from bagfd.database import clear_cache_for_platform

        mgr = PathLockManager(tmp_path / "locks")
        plat_dir = tmp_path / "zip_cache" / "japan-android"
        plat_dir.mkdir(parents=True)
        busy = plat_dir / "Pack_busy.zip"
        free = plat_dir / "Pack_free.zip"
        busy.write_bytes(b"BUSY")
        free.write_bytes(b"FREE")

        # Hold the busy file's lock while invalidation runs (simulates a
        # concurrent download/extract). It must be skipped; the free one goes.
        with mgr.lock(busy):
            clear_cache_for_platform(tmp_path / "zip_cache", "japan-android", mgr)

        assert busy.exists()       # in-use file preserved, not deleted/crashed
        assert not free.exists()   # idle file still cleared

    def test_removes_all_when_unlocked(self, tmp_path):
        from bagfd.database import clear_cache_for_platform

        mgr = PathLockManager(tmp_path / "locks")
        plat_dir = tmp_path / "zip_cache" / "japan-android"
        plat_dir.mkdir(parents=True)
        (plat_dir / "a.zip").write_bytes(b"A")
        (plat_dir / "b.zip").write_bytes(b"B")

        clear_cache_for_platform(tmp_path / "zip_cache", "japan-android", mgr)

        assert list(plat_dir.iterdir()) == []

    def test_nested_clear_skips_locked_file(self, tmp_path):
        from bagfd.database import clear_cache_for_platform

        mgr = PathLockManager(tmp_path / 'locks')
        nested = tmp_path / 'cache' / 'japan-ios' / 'iOS'
        nested.mkdir(parents=True)
        busy = nested / 'busy.bundle'
        free = nested / 'free.bundle'
        busy.write_bytes(b'BUSY')
        free.write_bytes(b'FREE')

        with mgr.lock(busy):
            clear_cache_for_platform(tmp_path / 'cache', 'japan-ios', mgr)
        assert busy.exists()
        assert not free.exists()

        clear_cache_for_platform(tmp_path / 'cache', 'japan-ios', mgr)
        assert not nested.exists()


class TestPruneStaleCache:
    """prune_stale_cache must keep files whose catalog entry+hash still match
    and evict everything else (dropped from the catalog, or hash-mismatched)."""

    def test_keeps_valid_removes_mismatch_and_orphan(self, tmp_path):
        from bagfd.database import prune_stale_cache

        plat_dir = tmp_path / "cache" / "global-android"
        (plat_dir / 'Android' / 'one').mkdir(parents=True)
        (plat_dir / 'Android' / 'two').mkdir(parents=True)
        valid = plat_dir / 'Android' / 'one' / 'valid.bundle'
        valid.write_bytes(b"KEEP")
        stale_hash = plat_dir / 'Android' / 'two' / 'stale_hash.bundle'
        stale_hash.write_bytes(b"OLD")
        orphan = plat_dir / 'Android' / 'two' / 'orphan.bundle'
        orphan.write_bytes(b"GONE")

        valid_hashes = {
            "Android/one/valid.bundle": ("md5", hashlib.md5(b"KEEP").hexdigest()),
            "Android/two/stale_hash.bundle": ("md5", hashlib.md5(b"NEW").hexdigest()),
            # orphan.bundle intentionally has no catalog row
        }

        prune_stale_cache(tmp_path / "cache", "global-android", valid_hashes)

        assert valid.exists()
        assert not stale_hash.exists()
        assert not orphan.exists()
        assert not (plat_dir / 'Android' / 'two').exists()

    def test_skips_locked_file_keeps_it(self, tmp_path):
        from bagfd.database import prune_stale_cache

        mgr = PathLockManager(tmp_path / "locks")
        plat_dir = tmp_path / "cache" / "global-android"
        plat_dir.mkdir(parents=True)
        busy = plat_dir / "busy.bundle"
        busy.write_bytes(b"BUSY")

        # No catalog entry -> would normally be pruned, but it's held locked
        # (simulates a concurrent downloader/extractor).
        with mgr.lock(busy):
            prune_stale_cache(tmp_path / "cache", "global-android", {}, mgr)

        assert busy.exists()


# ---------------------------------------------------------------------------
# Unfinished files: never left in the cache, never removed while being written
# ---------------------------------------------------------------------------

class _Chunks:
    """A streamed response; callables among the chunks are run, not yielded."""

    def __init__(self, *chunks):
        self.chunks = chunks

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        for chunk in self.chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            if callable(chunk):
                chunk()
            else:
                yield chunk


class _FakeSession:
    def __init__(self, respond):
        self.respond = respond

    def mount(self, prefix, adapter):
        pass

    def get(self, url, stream=True):
        return self.respond(url)


def _in_other_thread(func):
    errors = []

    def run():
        try:
            func()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(30)
    assert not thread.is_alive() and not errors, errors


def _zip_of(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _japan_client(root, monkeypatch, packs, cut=()):
    """A client whose fake server cuts the named packs halfway."""
    client = BlueArchiveGameFilesDownloader(data_dir=root)
    update_version(client.db_path, "japan-android", "1.0.0")
    served, rows = {}, []
    for pack, members in packs.items():
        data = _zip_of(members)
        served["https://jp/" + pack] = data
        rows.append((pack, "https://jp/" + pack, "crc32", str(zlib.crc32(data)),
                     len(data), sorted(members)))
    save_game_files(client.db_path, get_table_name("japan-android"), rows)

    def get(url, stream=True):
        data = served[url]
        if url.rsplit("/", 1)[1] in cut:
            return _Chunks(data[:len(data) // 2], requests.ConnectionError("cut"))
        return _Chunks(data)

    monkeypatch.setattr(client.session, "get", get)
    return client


class TestUnfinishedDownloads:
    def test_cut_download_leaves_no_file(self, tmp_path):
        from bagfd.downloader import part_path

        item = DownloadItem(url="u", dest=tmp_path / "cache" / "a.bin", size=8)
        session = _FakeSession(
            lambda url: _Chunks(b"half", requests.ConnectionError("cut")))
        assert download_files([item], session) == []
        assert not item.dest.exists()
        assert not part_path(item.dest).exists()

    @pytest.mark.parametrize("verify", ["hash", "size", "none"])
    def test_cut_pack_does_not_break_the_other_packs(
        self, tmp_path, monkeypatch, caplog, verify,
    ):
        client = _japan_client(tmp_path, monkeypatch, {
            "Good.zip": {"a.bundle": b"a" * 100},
            "Bad.zip": {"b.bundle": b"b" * 5000},
        }, cut={"Bad.zip"})
        paths = client.get_latest_files("*", "japan-android", verify=verify)
        assert [p.name for p in paths] == ["a.bundle"]
        assert "Retrieved 1 of 2" in caplog.text
        assert not (client.zip_cache / "japan-android" / "Bad.zip").exists()


class TestUnfinishedFilesAndCleanup:
    @pytest.mark.parametrize("clean", [
        lambda cache, locks: prune_stale_cache(cache, "global-android", {}, locks),
        lambda cache, locks: clear_cache_for_platform(cache, "global-android", locks),
    ], ids=["prune", "clear"])
    def test_part_file_survives_while_its_destination_is_locked(self, tmp_path, clean):
        from bagfd.downloader import part_path

        locks = PathLockManager(tmp_path / "locks")
        cache = tmp_path / "cache"
        part = part_path(cache / "global-android" / "sub" / "a.bin")
        part.parent.mkdir(parents=True)
        part.write_bytes(b"x")
        with locks.lock(cache / "global-android" / "sub" / "a.bin"):
            _in_other_thread(lambda: clean(cache, locks))
            assert part.exists()
        clean(cache, locks)
        assert not part.exists()

    @pytest.mark.parametrize("when", ["before_response", "between_chunks"])
    def test_download_succeeds_while_pruned(self, tmp_path, when):
        locks = PathLockManager(tmp_path / "locks")
        cache = tmp_path / "cache"
        dest = cache / "global-android" / "sub" / "a.bin"

        def prune():
            _in_other_thread(
                lambda: prune_stale_cache(cache, "global-android", {}, locks))

        def respond(url):
            if when == "before_response":
                prune()
                return _Chunks(b"ab", b"cd")
            return _Chunks(b"ab", prune, b"cd")

        item = DownloadItem(url="u", dest=dest, size=4)
        assert download_files([item], _FakeSession(respond), locks=locks) == [dest]
        assert dest.read_bytes() == b"abcd"

    def test_open_part_retries_when_directory_vanishes(self, tmp_path, monkeypatch):
        import builtins

        part = tmp_path / "sub" / "a.bin.bagfd-part"
        removed = []

        def open_after_cleanup(path, mode):
            if not removed:
                # Cleanup removes the empty directory just before the open.
                part.parent.rmdir()
                removed.append(True)
            return builtins.open(path, mode)

        monkeypatch.setattr(bagfd.downloader, "open", open_after_cleanup, raising=False)
        with bagfd.downloader.open_part(part) as f:
            f.write(b"x")
        assert removed and part.read_bytes() == b"x"

    @pytest.mark.parametrize("verify", ["hash", "size"])
    def test_extraction_survives_cache_clear(self, tmp_path, monkeypatch, verify):
        client = _japan_client(
            tmp_path, monkeypatch, {"One.zip": {"a.bundle": b"a" * 100}})
        real = bagfd.client.shutil.copyfileobj
        cleared = []

        def copy_after_clear(src, dst, length):
            _in_other_thread(lambda: clear_cache_for_platform(
                client.data_dir / "download_cache", "japan-android",
                client._file_locks))
            cleared.append(True)
            return real(src, dst, length)

        monkeypatch.setattr(bagfd.client.shutil, "copyfileobj", copy_after_clear)
        paths = client.get_latest_files("*", "japan-android", verify=verify)
        assert cleared
        assert [p.read_bytes() for p in paths] == [b"a" * 100]


class TestPathLockMemory:
    """A long-lived client must not keep an entry for every path it ever locked."""

    def test_entries_are_dropped_after_every_kind_of_use(self, tmp_path):
        locks = PathLockManager(tmp_path / "locks")
        with locks.lock(tmp_path / "a"):
            def busy():
                with locks.try_lock(tmp_path / "a") as acquired:
                    assert not acquired
            _in_other_thread(busy)
        with locks.try_lock(tmp_path / "b") as acquired:
            assert acquired
        with pytest.raises(RuntimeError):
            with locks.lock(tmp_path / "c"):
                raise RuntimeError("inside the block")
        with pytest.raises(RuntimeError):
            with locks.try_lock(tmp_path / "d"):
                raise RuntimeError("inside the block")
        assert locks._thread_locks == {}

    def test_entry_is_dropped_when_the_file_lock_cannot_be_taken(
        self, tmp_path, monkeypatch,
    ):
        locks = PathLockManager(tmp_path / "locks")

        def unavailable(*args, **kwargs):
            raise OSError("no lock file")

        monkeypatch.setattr(bagfd.downloader, "FileLock", unavailable)
        for method in (locks.lock, locks.try_lock):
            with pytest.raises(OSError):
                with method(tmp_path / "a"):
                    pass
        assert locks._thread_locks == {}

    def test_threads_still_exclude_each_other_while_entries_come_and_go(
        self, tmp_path, monkeypatch,
    ):
        # Without the file lock, only the per-path thread lock keeps threads
        # apart, so dropping an entry too early shows up as two holders.
        monkeypatch.setattr(
            bagfd.downloader, "FileLock", lambda *a, **k: contextlib.nullcontext())
        locks = PathLockManager(tmp_path / "locks")
        paths = [tmp_path / "a", tmp_path / "b"]
        holders = {path: 0 for path in paths}
        overlaps = []
        count = threading.Lock()

        def work(index):
            for turn in range(150):
                path = paths[(index + turn) % 2]
                with locks.lock(path):
                    with count:
                        holders[path] += 1
                        if holders[path] > 1:
                            overlaps.append(path)
                    time.sleep(0.0002)
                    with count:
                        holders[path] -= 1

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        assert not any(thread.is_alive() for thread in threads)
        assert not overlaps
        assert locks._thread_locks == {}
