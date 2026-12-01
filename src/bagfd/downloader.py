"""Concurrent file downloading with cache reuse.

`download_files` fetches a batch of `DownloadItem`s in parallel. Before fetching
each item it decides whether an existing local file can be reused, governed by
`VerifyMethod` (defined in `bagfd.enums`):

- ``VerifyMethod.HASH`` (default): reuse only if the file's hash matches the
  expected one (md5 or crc32, per ``hash_type``). Most correct, reads the file.
- ``VerifyMethod.SIZE``: reuse if the byte size matches. Cheap.
- ``VerifyMethod.NONE``: reuse if the file simply exists. Cheapest.

`VerifyMethod` is a `StrEnum`, so plain strings ("hash", "size", "none") work.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

import requests
from filelock import FileLock, Timeout
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .enums import VerifyMethod

if TYPE_CHECKING:
    from .progress import ProgressReporter

logger = logging.getLogger(__name__)

PART_SUFFIX = ".bagfd-part"


def part_path(dest: Path) -> Path:
    """Where ``dest`` is written until it is complete.

    The name follows from the destination, so cache cleanup can tell which
    lock guards an unfinished file.
    """
    return dest.with_name(dest.name + PART_SUFFIX)


def lock_target(entry: Path) -> Path:
    """The path whose lock guards ``entry``: for a part file, its destination."""
    if entry.name.endswith(PART_SUFFIX):
        return entry.with_name(entry.name[: -len(PART_SUFFIX)])
    return entry


def open_part(part: Path) -> BinaryIO:
    """Create ``part`` anew for writing, along with its directory.

    The caller holds the destination's lock, so there is one writer. A leftover
    from an interrupted run is removed first.
    """
    for last_try in (False, True):
        try:
            part.parent.mkdir(parents=True, exist_ok=True)
            part.unlink(missing_ok=True)
            return open(part, "xb")
        except FileNotFoundError:
            # Cache cleanup may remove the still-empty directory in between.
            if last_try:
                raise


class PathLockManager:
    """Serialize access to a cache file across both threads and processes.

    The same cache file can be touched concurrently by several download threads
    of one client *and* by separate client processes that share a cache
    directory. Opening it twice at once corrupts a partial download or, on
    Windows, fails outright (``WinError 32``). For each destination path this
    layers a process-local ``threading.Lock`` (mutual exclusion between threads)
    over a cross-process ``filelock.FileLock`` (mutual exclusion between
    processes). The ``threading.Lock`` is required because ``FileLock`` is
    thread-local by default and would not reliably exclude sibling threads on
    its own.

    Lock files live in a central ``lock_dir`` keyed by a hash of the resolved
    path, so they never litter the cache or the user's output directory. A
    path's thread lock is kept only while someone holds or waits for it, so a
    long-lived client doesn't grow with every file it has ever touched.
    """

    def __init__(self, lock_dir: Path, timeout: float = 300):
        self.lock_dir = Path(lock_dir)
        self.timeout = timeout
        self._guard = threading.Lock()
        # key -> [thread lock, number of threads holding or waiting for it]
        self._thread_locks: dict[str, list] = {}

    def _key(self, path: Path) -> str:
        return hashlib.sha1(str(Path(path).resolve()).encode()).hexdigest()

    @contextmanager
    def _thread_lock(self, key: str):
        """The thread lock of ``key``, kept for as long as the block runs."""
        with self._guard:
            entry = self._thread_locks.get(key)
            if entry is None:
                entry = self._thread_locks[key] = [threading.Lock(), 0]
            # Counted before acquiring, so a waiter keeps the entry alive.
            entry[1] += 1
        try:
            yield entry[0]
        finally:
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._thread_locks[key]

    @contextmanager
    def lock(self, path: Path):
        """Hold the combined thread+process lock for ``path`` for the block."""
        key = self._key(path)
        with self._thread_lock(key) as thread_lock:
            self.lock_dir.mkdir(parents=True, exist_ok=True)
            file_lock = FileLock(str(self.lock_dir / f"{key}.lock"), timeout=self.timeout)
            with thread_lock, file_lock:
                yield

    @contextmanager
    def try_lock(self, path: Path):
        """Non-blocking acquire; yield True if the lock is held, else False.

        Lets cache invalidation delete a file only when no downloader or
        extractor currently holds it — so a stale file that is still in use is
        skipped (and cleaned later) instead of being removed mid-use, which on
        Windows raises ``WinError 32`` and on Linux strands the open reader.
        """
        key = self._key(path)
        with self._thread_lock(key) as thread_lock:
            if not thread_lock.acquire(blocking=False):
                yield False
                return
            try:
                self.lock_dir.mkdir(parents=True, exist_ok=True)
                file_lock = FileLock(str(self.lock_dir / f"{key}.lock"), timeout=0)
                try:
                    file_lock.acquire()
                except Timeout:
                    yield False
                    return
                try:
                    yield True
                finally:
                    file_lock.release()
            finally:
                thread_lock.release()


@dataclass
class DownloadItem:
    """A single file to download.

    Args:
        url: Source URL.
        dest: Local destination path.
        size: Expected size in bytes (used by ``VerifyMethod.SIZE`` / hash fallback).
        hash_type: ``"md5"`` or ``"crc32"`` (used by ``VerifyMethod.HASH``).
        hash_value: Expected hash — md5 hex string, or crc32 as a decimal string.
        sidecar: A file describing the current content of ``dest``; removed
            before ``dest`` is rewritten.
    """

    url: str
    dest: Path
    size: int | None = None
    hash_type: str | None = None
    hash_value: str | None = None
    sidecar: Path | None = None


def _hash_matches(path: Path, hash_type: str, hash_value: str) -> bool:
    """Return True if ``path``'s hash equals ``hash_value`` for ``hash_type``.

    Supports md5 (compared as a hex string, case-insensitive) and crc32
    (compared as a decimal string; accepts both unsigned and signed-32 forms
    since catalogs vary). Unknown hash types return False.
    """
    ht = hash_type.lower()
    if ht == "md5":
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest().lower() == str(hash_value).strip().lower()
    if ht == "crc32":
        crc = 0
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                crc = zlib.crc32(chunk, crc)
        crc &= 0xFFFFFFFF
        expected = str(hash_value).strip()
        return str(crc) == expected or str(crc - 2**32) == expected
    return False


def _is_valid_cache(item: DownloadItem, verify: VerifyMethod) -> bool:
    """Decide whether the existing file at ``item.dest`` can be reused."""
    if not item.dest.exists():
        return False
    if verify == VerifyMethod.NONE:
        return True
    if verify == VerifyMethod.SIZE:
        return item.size is not None and item.dest.stat().st_size == item.size
    # VerifyMethod.HASH — fall back to a size check if no hash is available.
    if item.hash_type and item.hash_value is not None:
        return _hash_matches(item.dest, item.hash_type, item.hash_value)
    return item.size is not None and item.dest.stat().st_size == item.size


def _download_one(
    item: DownloadItem,
    session: requests.Session,
    verify: VerifyMethod = VerifyMethod.HASH,
    force: bool = False,
    locks: PathLockManager | None = None,
    progress: ProgressReporter | None = None,
) -> Path:
    """Download a single item, reusing a valid cached file unless ``force``.

    A cached file that fails verification is deleted and re-downloaded. When
    ``locks`` is given, the whole reuse-or-download decision runs under that
    path's lock so a concurrent thread or process can't read or overwrite the
    file mid-write; once the lock is held the cache is re-checked, so a waiter
    reuses the file the prior holder just finished instead of re-downloading.
    """
    cm = locks.lock(item.dest) if locks is not None else nullcontext()
    with cm:
        if not force:
            if progress is not None and _would_hash(item, verify):
                progress.verifying()
            if _is_valid_cache(item, verify):
                logger.debug("Cache hit: %s", item.dest.name)
                return item.dest
        transfer = None if progress is None else progress.transfer(item.dest, item.size)
        try:
            _fetch(item, session, transfer)
        except BaseException:
            if transfer is not None:
                transfer.fail()
            raise
        if transfer is not None:
            transfer.done()
        logger.debug("Downloaded: %s", item.dest.name)
        return item.dest


def _would_hash(item: DownloadItem, verify: VerifyMethod) -> bool:
    """Whether checking the cached copy of ``item`` means reading all of it."""
    return (
        verify not in (VerifyMethod.NONE, VerifyMethod.SIZE)
        and bool(item.hash_type) and item.hash_value is not None
        and item.dest.exists()
    )


def _fetch(item: DownloadItem, session: requests.Session, transfer) -> None:
    """Replace ``item.dest`` with a fresh download, counting into ``transfer``."""
    if item.sidecar is not None:
        try:
            item.sidecar.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove %s: %s", item.sidecar.name, exc)
    if item.dest.exists():
        item.dest.unlink()
    response = session.get(item.url, stream=True)
    response.raise_for_status()
    # Written beside the destination and renamed once complete, so a cut
    # download is never taken for a cached file.
    part = part_path(item.dest)
    try:
        with open_part(part) as f:
            for chunk in response.iter_content(chunk_size=65536):
                f.write(chunk)
                if transfer is not None:
                    transfer.add(len(chunk))
        os.replace(part, item.dest)
    finally:
        part.unlink(missing_ok=True)


def download_files(
    items: list[DownloadItem],
    session: requests.Session,
    workers: int = 10,
    show_progress: bool = False,
    verify: VerifyMethod = VerifyMethod.HASH,
    force: bool = False,
    locks: PathLockManager | None = None,
    progress: ProgressReporter | None = None,
) -> list[Path]:
    """Download ``items`` concurrently and return the local paths that succeeded.

    Args:
        items: Files to download.
        session: Requests session (gets a retrying HTTP adapter mounted).
        workers: Number of parallel download threads.
        show_progress: Show a tqdm progress bar if tqdm is installed.
        verify: Cache-reuse strategy (see `VerifyMethod`).
        force: Always re-download, ignoring any cached file.
        locks: Optional `PathLockManager` to serialize concurrent access to each
            destination across threads and processes sharing the cache.
        progress: Optional `ProgressReporter`; this call is one of its batches.

    Failed downloads are logged and omitted from the returned list.
    """
    if not items:
        return []

    retry = Retry(total=3, backoff_factor=0.5, status_forcelist=(500, 502, 503, 504))
    adapter = HTTPAdapter(max_retries=retry, pool_connections=workers, pool_maxsize=workers)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    try:
        from tqdm import tqdm
        has_tqdm = True
    except ImportError:
        has_tqdm = False

    results: list[Path] = []

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_dest = {
                executor.submit(
                    _download_one, item, session, verify, force, locks, progress,
                ): item.dest
                for item in items
            }
            futures_iter = (
                tqdm(as_completed(future_to_dest), total=len(items), desc="Downloading", unit="file")
                if show_progress and has_tqdm
                else as_completed(future_to_dest)
            )
            for future in futures_iter:
                try:
                    results.append(future.result())
                except Exception as e:
                    dest = future_to_dest[future]
                    logger.warning("Failed %s: %s", dest.name, e)
    finally:
        if progress is not None:
            progress.finish_batch()

    return results
