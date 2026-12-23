"""Blue Archive game-file client.

`BlueArchiveGameFilesDownloader` is the high-level entry point. It keeps a fixed
**data directory** (catalog DB + the JP zip cache) and exposes three
file-oriented operations, each scoped to a single platform:

- `query` — search the catalog, return rich `FileInfo` metadata.
- `get_latest_files` — make sure the latest matching files exist in a *cache
  directory* and return their paths there (download-or-reuse).
  `get_download_size` reports beforehand how many bytes that is expected to
  download for records returned by `query`.
- `download` — download the latest matching files into a *user output
  directory* and return a `DownloadResult`.

Storage layout (all under ``data_dir``, except the per-call download dirs and
an optionally overridden catalog DB):

- ``data_dir/catalog.db``       — the file catalog (path overridable via ``db_path``,
                                  e.g. to keep it off shared/network-backed storage)
- ``data_dir/zip_cache/<plat>`` — cached JP zip packs (shared by download/get),
                                  each with its ``<pack>.meta.json`` (see `zipmeta`)
- ``data_dir/tmp``              — temporary files for the JP bootstrap downloads
- ``cache_dir/<plat>/<path>``   — files returned by `get_latest_files`, using
                                  catalog or ZIP member paths (default
                                  ``data_dir/download_cache``)
- ``output_dir``                — files delivered by `download` (default ``./download``)

Platform, server, verify, and filter options are `StrEnum`s, so enum members
and their string values ("global-android", "global", "hash", "glob", …) are
interchangeable.
"""
from __future__ import annotations

import logging
import os
import shutil
import stat
import threading
import zipfile
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Literal

import requests

from .database import (
    clear_cache_for_platform,
    clear_platform_db,
    get_cached_japan_api_url,
    get_file_hashes,
    get_game_files_by_path,
    get_revision,
    get_stored_version,
    get_table_name,
    init_database,
    prune_stale_cache,
)
from .downloader import (
    DownloadItem,
    PathLockManager,
    _hash_matches,
    download_files,
    open_part,
    part_path,
)
from .enums import DownloadStage, FilterMethod, Platform, Server, VerifyMethod
from .fetchers import fetch_global, fetch_japan_servers
from .filter import FileFilter
from .maintenance import japan_maintenance_end
from .progress import ProgressReporter
from .search import FileLimit, find_japan_names, search_catalog
from .models import (
    DownloadProgress,
    DownloadResult,
    FileInfo,
    PackInfo,
    ResourceUnavailableError,
    TooManyFilesError,
)
from .targets import SUPPORTED_TARGETS, normalize_target, resolve_targets, split_target
from .zipmeta import discard_meta, file_matches, load_meta, meta_path, write_meta

logger = logging.getLogger(__name__)

_ALL_PLATFORMS = SUPPORTED_TARGETS


def _forward(progress: ProgressReporter | None) -> dict:
    """``progress`` as a keyword argument, left out when there is none."""
    return {} if progress is None else {"progress": progress}


def _is_cached(path: Path, size: int | None, verify: VerifyMethod) -> bool:
    """Whether ``path`` looks reusable: it exists and, unless ``verify=NONE``,
    has ``size`` bytes. Nothing is hashed.
    """
    try:
        # One stat: another client may delete the file at any moment.
        info = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    return verify == VerifyMethod.NONE or info.st_size == size


def _extract_member(zf: zipfile.ZipFile, member: str, target: Path) -> None:
    """Extract ``member`` to ``target`` in chunks, replacing it only on success.

    The caller holds ``target``'s path lock.
    """
    # Resolved so that a symlinked target is written through, not replaced.
    dest = target.resolve()
    # Created with open() rather than mkstemp() to keep umask-based permissions.
    temp = part_path(dest)
    try:
        with zf.open(member) as src, open_part(temp) as dst:
            shutil.copyfileobj(src, dst, 64 * 1024)
        if dest.exists():
            shutil.copymode(dest, temp)
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)


def _member_target(
    dest_dir: Path, dest_root: Path, member: str, with_path: bool,
) -> Path | None:
    """Where ``member`` goes under ``dest_dir``, or None if it would escape it."""
    target = dest_dir / (member if with_path else Path(member).name)
    try:
        if target.resolve().is_relative_to(dest_root):
            return target
    except ValueError:
        pass
    logger.warning(f"Blocked path traversal attempt: {member}")
    return None


class BlueArchiveGameFilesDownloader:
    """Download Blue Archive game files across supported server/platform targets.

    Args:
        data_dir: Fixed directory for the catalog DB (unless ``db_path`` is given)
            and the JP zip cache. Defaults to ``$BAGFD_DATA_DIR`` or
            ``platformdirs.user_data_dir("BAGFD")``.
        db_path: Optional override for the catalog DB's file path, independent of
            ``data_dir``. Defaults to ``$BAGFD_DB_PATH`` or ``data_dir/catalog.db``.
            Use this to keep the DB off storage that doesn't support the POSIX file
            locking SQLite's WAL mode relies on (e.g. a shared network volume),
            while still sharing ``data_dir`` for the zip cache.
        proxy: Optional HTTP/HTTPS proxy URL applied to all requests.
    """

    def __init__(
        self,
        data_dir: Path | None = None,
        db_path: Path | None = None,
        proxy: str | None = None,
    ):
        if data_dir is None:
            env = os.environ.get("BAGFD_DATA_DIR")
            if env:
                data_dir = Path(env)
            else:
                from platformdirs import user_data_dir
                data_dir = Path(user_data_dir("BAGFD"))
        self.data_dir = Path(data_dir)

        if db_path is None:
            env = os.environ.get("BAGFD_DB_PATH")
            db_path = Path(env) if env else self.data_dir / "catalog.db"
        self.db_path = Path(db_path)
        self.zip_cache = self.data_dir / "zip_cache"

        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0',
            'x-cv': '3172501',
            'x-sv': '29',
            'x-abis': 'arm64-v8a,armeabi-v7a,armeabi',
            'x-gp': '1',
        })
        if proxy:
            self.session.proxies = {'http': proxy, 'https': proxy}

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        init_database(self.db_path)

        self._update_locks: dict[str, threading.Lock] = {
            p: threading.Lock() for p in _ALL_PLATFORMS
        }
        # Serializes access to shared cache files (the JP zip cache especially)
        # so multiple clients/threads don't open the same file at once.
        self._file_locks = PathLockManager(self.data_dir / "locks")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def query(
        self,
        pattern: str | list[str] | list[FileFilter],
        platform: Platform | str,
        filter_method: FilterMethod = FilterMethod.AUTO,
        update_background: bool = False,
        *,
        server: Server | str | None = None,
        match_case: bool = False,
        refresh: bool = True,
    ) -> list[FileInfo]:
        """Search the catalog for files matching ``pattern`` on one target.

        Several patterns can be searched in one call, which reads the catalog
        once instead of once per pattern. By default refreshes the catalog if
        stale, then returns metadata only — nothing is downloaded. Pass
        ``refresh=False`` to read only the stored catalog with no network
        check and no change to stored state such as ``last_check``.

        Args:
            pattern: A filename pattern, a list of patterns, or a list of
                `bagfd.filter.FileFilter` objects. A file is returned if any
                one of them matches it.
            platform: A legacy target, or a device platform when ``server`` is
                supplied (``all`` is not accepted).
            server: Optional server for the split server/platform form.
            filter_method: Matching strategy (see `FilterMethod`) for string
                patterns; ``AUTO`` is detected for each pattern on its own.
            match_case: If True, letter case must match exactly (default
                False: case is ignored). Applies to string patterns.
            update_background: If True, a due catalog refresh is kicked off on
                a daemon thread instead of blocking this call. The query then
                runs against whatever is currently in the catalog — possibly
                stale, or empty if this target has never been fetched. At
                most one background refresh runs per target at a time;
                redundant calls while one is in flight are skipped. Ignored
                when ``refresh`` is False.
            refresh: If True (default), refresh the catalog when a check is
                due before searching. If False, use only the local database:
                no ``_ensure_fresh()``, no network, and no update to
                ``last_check`` or other stored state.

        Returns:
            One flat list with a `FileInfo` per matching bundle file, in catalog
            order. A file matched by several patterns appears once. An empty
            pattern list returns ``[]`` without checking the target or the
            catalog.

        Raises:
            ValueError: If the selected server/platform target or
                ``filter_method`` is invalid, or ``filter_method`` /
                ``match_case`` are given with `FileFilter` objects, which carry
                their own.
            TypeError: If ``pattern`` is not a string, a list of strings or a
                list of `FileFilter` objects.
        """
        if isinstance(pattern, list) and not pattern:
            return []
        filters = self._query_filters(pattern, filter_method, match_case)
        platform = self._validate_platform(platform, server=server)
        if refresh:
            self._ensure_fresh(platform, background=update_background)
        return self._query_platform(filters, platform)

    def get_latest_files(
        self,
        pattern: str | list[str] | list[FileInfo],
        platform: Platform | str | None = None,
        cache_dir: Path | None = None,
        verify: VerifyMethod = VerifyMethod.HASH,
        filter_method: FilterMethod = FilterMethod.AUTO,
        workers: int = 10,
        show_progress: bool = False,
        max_files: int | None = 50,
        *,
        server: Server | str | None = None,
        max_files_scope: Literal["total", "per_pattern"] = "total",
        match_case: bool = False,
        on_progress: Callable[[DownloadProgress], None] | None = None,
    ) -> list[Path]:
        """Ensure the latest matching files exist in ``cache_dir`` and return them.

        Downloads anything missing or stale and reuses what is already valid
        (per ``verify``), so the result is always the current version — whether
        freshly fetched or served from cache. For Japan, zip packs are cached in
        the shared zip cache and the matching members are extracted into
        ``cache_dir``. Once a pack has matched its catalog hash, later calls
        check only the requested extracted files against the pack's stored
        member metadata and re-extract any that fail (see `zipmeta`).

        When ``pattern`` is a list of ``FileInfo`` records, the catalog is
        checked for each selected file after the normal freshness check. Records
        no longer present are skipped with a warning. If only some current files
        can be retrieved, their paths are returned with a warning; if none can
        be retrieved, `ResourceUnavailableError` is raised.

        When ``pattern`` is a list of strings, files matching any pattern are
        included once. The same ``filter_method`` is applied to every pattern.

        Args:
            pattern: Filename pattern, list of filename patterns, or selected
                ``FileInfo`` records from `query()`. When records are supplied,
                every record must belong to the same target and their current
                catalog entries are used.
            platform: Required for a filename pattern or list of patterns. For
                ``FileInfo`` records, inferred from the records and optionally
                accepted as a check.
            server: Optional server for the split server/platform form used with
                a filename pattern, list of patterns, or explicit ``platform``
                check.
            cache_dir: Where to store/return files, preserving their catalog paths.
                Defaults to ``data_dir/download_cache``.
            verify: Cache-reuse strategy (see `VerifyMethod`).
            filter_method: Matching strategy (see `FilterMethod`); applies to
                string patterns and each pattern in a list of strings.
            workers: Parallel download workers.
            show_progress: Show a progress bar if tqdm is installed.
            max_files: Raise `TooManyFilesError` if a filename pattern or
                pattern list matches more than this many files (default 50;
                pass ``None`` for unlimited). Selected ``FileInfo`` records are
                not limited.
            max_files_scope: For a list of patterns, ``"total"`` checks the
                combined unique results (default), while ``"per_pattern"``
                checks each pattern independently before combining results.
                A single string is checked as one pattern; ``FileInfo`` lists
                are not limited by ``max_files``.
            match_case: If True, letter case must match exactly (default
                False: case is ignored). Applies to string patterns only.
            on_progress: Optional callback receiving `DownloadProgress` reports.
                It is called from the calling thread and from worker
                threads, never concurrently. Return quickly (a slow callback
                slows the downloads), and don't call back into this client or
                wait for the calling thread (that can deadlock). An exception it raises is logged once and otherwise
                ignored. There is no "finished" report; the call returning is
                the end. Stages can repeat, and ones that don't happen are not
                reported. Byte numbers cover this call only; the total is an
                estimate that can rise or fall.

        Returns:
            Paths to the matching files inside ``cache_dir``.

        Raises:
            ValueError: If the target is invalid, does not match the records,
                records span targets, a Global record has no catalog path, or
                ``max_files_scope`` is invalid.
            TypeError: If ``pattern`` is not a string, list of strings, or list
                of ``FileInfo`` records.
            TooManyFilesError: If matches exceed ``max_files``.
            ResourceUnavailableError: If current catalog matches exist but none
                can be retrieved.
        """
        if max_files_scope not in ("total", "per_pattern"):
            raise ValueError("max_files_scope must be 'total' or 'per_pattern'")

        selected_files: list[FileInfo] | None = None
        pattern_list: list[str] | None = None
        if isinstance(pattern, str):
            if platform is None:
                raise ValueError("platform is required when pattern is a string")
            target = self._validate_platform(platform, server=server)
        elif isinstance(pattern, list):
            if not pattern:
                return []

            if all(isinstance(item, str) for item in pattern):
                pattern_list = [item for item in pattern if isinstance(item, str)]
                if platform is None:
                    raise ValueError("platform is required when pattern is a list of strings")
                target = self._validate_platform(platform, server=server)
            elif all(isinstance(item, FileInfo) for item in pattern):
                selected_files = [
                    item for item in pattern if isinstance(item, FileInfo)
                ]
                target = self._records_target(selected_files)

                if server is not None and platform is None:
                    raise ValueError("platform is required when server is supplied")
                if platform is not None:
                    requested_platform = self._validate_platform(platform, server=server)
                    if requested_platform != target:
                        raise ValueError("platform does not match the FileInfo target")
            else:
                raise TypeError(
                    "pattern list must contain only strings or only FileInfo records"
                )
        else:
            raise TypeError(
                "pattern must be a string, list of strings, or list of FileInfo records"
            )

        cache_dir = Path(cache_dir) if cache_dir is not None else self.data_dir / "download_cache"
        progress = None if on_progress is None else ProgressReporter(on_progress)
        self._ensure_fresh(target, cache_dir=cache_dir, **_forward(progress))

        if selected_files is None:
            if pattern_list is None:
                assert isinstance(pattern, str)
                f = FileFilter(pattern, filter_method, match_case)
                limit = None if max_files is None else FileLimit(max_files, "rows")
                matches = self._query_platform([f], target, limit)
            else:
                filters = [FileFilter(item, filter_method, match_case) for item in pattern_list]
                limit = (
                    None if max_files is None else FileLimit(max_files, max_files_scope)
                )
                matches = self._query_platform(filters, target, limit)
        else:
            matches = self._current_records(target, selected_files)
            if not matches:
                return []

        platform_cache = cache_dir / target
        platform_cache.mkdir(parents=True, exist_ok=True)
        if progress is not None:
            progress.expect(self._pending_downloads(target, matches, cache_dir, verify))

        target_server, _device = split_target(target)
        if target_server is Server.GLOBAL:
            items = self._global_items(matches, platform_cache)
            delivered = download_files(
                items, self.session, workers, show_progress, verify=verify,
                locks=self._file_locks, **_forward(progress),
            )
            if items and not delivered:
                raise ResourceUnavailableError(
                    f"None of the {len(items)} current game file(s) for {target} "
                    f"could be retrieved — could not connect to the game server; try again later"
                )
            if len(delivered) < len(items):
                logger.warning(
                    "Retrieved %d of %d current game file(s) for %s; returning available files",
                    len(delivered), len(items), target,
                )
            return delivered

        # Japan: fetch zip packs into the shared zip cache, extract matches.
        zips_dir = self.zip_cache / target
        packs = self._group_japan(matches, zips_dir, verify)
        delivered = self._get_japan_cached(
            packs, zips_dir, platform_cache, verify, workers, show_progress,
            **_forward(progress),
        )
        expected = len({fi.name for fi in matches})
        if expected and not delivered:
            raise ResourceUnavailableError(
                f"None of the {expected} current game file(s) for {target} could be "
                f"retrieved — could not connect to the game server; try again later",
                maintenance_until=self.get_maintenance_end(Server.JAPAN),
            )
        if len(delivered) < expected:
            logger.warning(
                "Retrieved %d of %d current game file(s) for %s; returning available files",
                len(delivered), expected, target,
            )
        return delivered

    def get_download_size(
        self,
        files: list[FileInfo],
        cache_dir: Path | None = None,
        verify: VerifyMethod = VerifyMethod.HASH,
    ) -> int:
        """Bytes `get_latest_files` is expected to download for ``files``.

        Meant for asking a user to confirm a download. Pass the same
        ``cache_dir`` and ``verify`` to both calls. Like `get_latest_files`,
        the records are looked up in the current catalog, records no longer
        in it are skipped with a warning, and a catalog check that is due runs
        first. If the catalog changed, stale cache files are pruned then, which
        hashes cached files and can take a while. Sizing itself downloads no
        game file, hashes nothing and opens no ZIP: a cached Global file or
        Japan pack is judged by its presence and, unless ``verify=NONE``, its
        size. A pack counts once however many selected files it holds, and
        extracted Japan files whose pack is missing don't make it cached.

        The result is an estimate. The real download can differ if a cached
        file or pack is damaged or outdated but has the expected size (a large
        pack preferred because it was cached may then be downloaded again), if
        the catalog or cache changes before the fetch, or if a download fails
        or is retried. With a custom ``cache_dir``, a catalog change picked up
        by `query()` does not prune that directory, so outdated files in it
        can be counted as cached. `download` and `download_files` re-download
        Global files regardless, so this does not describe them.

        Args:
            files: `FileInfo` records returned by `query()`, all of one target.
            cache_dir: Cache directory that will be passed to `get_latest_files`.
            verify: Cache-reuse strategy that will be passed to it.

        Returns:
            The number of bytes; 0 if no game file needs downloading.

        Raises:
            TypeError: If ``files`` is not a list of `FileInfo` records.
            ValueError: If records span targets, a Global record has no catalog
                path, or a Global catalog path escapes the cache directory.
            ResourceUnavailableError: If the first catalog download fails.
        """
        if not isinstance(files, list) or not all(
            isinstance(item, FileInfo) for item in files
        ):
            raise TypeError("files must be a list of FileInfo records")
        if not files:
            return 0
        target = self._records_target(files)
        cache_dir = Path(cache_dir) if cache_dir is not None else self.data_dir / "download_cache"
        self._ensure_fresh(target, cache_dir=cache_dir)
        matches = self._current_records(target, files)
        return sum(self._pending_downloads(target, matches, cache_dir, verify).values())

    def download(
        self,
        pattern: str,
        platform: Platform | str,
        output_dir: str | Path = "./download",
        with_path: bool = False,
        verify: VerifyMethod = VerifyMethod.HASH,
        filter_method: FilterMethod = FilterMethod.AUTO,
        workers: int = 10,
        show_progress: bool = False,
        max_files: int | None = 50,
        *,
        server: Server | str | None = None,
        match_case: bool = False,
    ) -> DownloadResult:
        """Download the latest matching files into ``output_dir``.

        Files are written fresh into ``output_dir`` (Global bundles are always
        re-downloaded). For Japan, zip packs are fetched into the shared zip
        cache (reused when valid) and the matching members are extracted into
        ``output_dir``.

        Args:
            pattern: Filename pattern.
            platform: A legacy target, or a device platform when ``server`` is
                supplied (``all`` is not accepted).
            server: Optional server for the split server/platform form.
            output_dir: Destination directory. Defaults to ``./download``.
            with_path: If True, recreate each file's original relative path
                under ``output_dir``; if False (default), write files flat by
                their basename.
            verify: Cache-reuse strategy for the JP zip cache (see `VerifyMethod`).
            filter_method: Matching strategy (see `FilterMethod`).
            workers: Parallel download workers.
            show_progress: Show a progress bar if tqdm is installed.
            max_files: Raise `TooManyFilesError` if more than this many match
                (``None`` = unlimited).
            match_case: If True, letter case must match exactly (default
                False: case is ignored).

        Returns:
            A `DownloadResult` with the delivered paths, count, and total bytes.

        Note:
            Global flat output can overwrite files from different catalog paths
            when they share a basename. Use ``with_path=True`` to preserve their
            relative paths.

        Raises:
            ValueError: If the selected server/platform target is invalid.
            TooManyFilesError: If matches exceed ``max_files``.
        """
        platform = self._validate_platform(platform, server=server)
        self._ensure_fresh(platform)

        f = FileFilter(pattern, filter_method, match_case)
        limit = None if max_files is None else FileLimit(max_files, "rows")
        matches = self._query_platform([f], platform, limit)

        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)

        target_server, _device = split_target(platform)
        if target_server is Server.GLOBAL:
            items = [
                DownloadItem(
                    url=fi.url,
                    dest=out / (fi.path if with_path else fi.name),
                    size=fi.size, hash_type=fi.hash_type, hash_value=fi.hash_value,
                )
                for fi in matches
            ]
            delivered = download_files(items, self.session, workers, show_progress, verify=verify, force=True, locks=self._file_locks)
        else:
            zips_dir = self.zip_cache / platform
            packs = self._group_japan(matches, zips_dir, verify)
            self._fetch_japan_zips(packs, zips_dir, verify, workers, show_progress)
            delivered = self._extract_japan(packs, zips_dir, out, with_path=with_path, overwrite=True)

        total = sum(p.stat().st_size for p in delivered if p.exists())
        return DownloadResult(files=delivered, output_dir=out, total_bytes=total)

    def download_files(
        self,
        files: list[FileInfo],
        output_dir: str | Path = "./download",
        with_path: bool = False,
        verify: VerifyMethod = VerifyMethod.HASH,
        workers: int = 10,
        show_progress: bool = False,
    ) -> DownloadResult:
        """Download the supplied FileInfo records into ``output_dir``.

        Uses the URLs and metadata in ``files`` directly without refreshing or
        querying the catalog. Every record must belong to the same target.

        Note:
            Global flat output can overwrite files from different catalog paths
            when they share a basename. Use ``with_path=True`` to preserve their
            relative paths.

        Args:
            files: Selected Global or Japan records returned by `query()`.
            output_dir: Directory to receive the downloaded files.
            with_path: Preserve each file's relative path under ``output_dir``.
            verify: Cache verification strategy for Japan ZIP packs.
            workers: Maximum number of concurrent downloads.
            show_progress: Show a progress bar if tqdm is installed.

        Raises:
            ValueError: If records span targets or a destination escapes its root.
        """
        out = Path(output_dir)
        if not files:
            out.mkdir(parents=True, exist_ok=True)
            return DownloadResult(files=[], output_dir=out, total_bytes=0)

        platforms = [self._validate_composite_target(fi.platform) for fi in files]
        platform = platforms[0]
        if any(p != platform for p in platforms[1:]):
            raise ValueError("All FileInfo records must belong to one target")

        out.mkdir(parents=True, exist_ok=True)
        target_server, _device = split_target(platform)
        if target_server is Server.GLOBAL:
            output_root = out.resolve()
            items = []
            for fi in files:
                relative_path = fi.path if with_path else fi.name
                if relative_path is None:
                    raise ValueError("Global FileInfo is missing its output path")
                dest = out / relative_path
                if not dest.resolve().is_relative_to(output_root):
                    raise ValueError(
                        f"FileInfo destination escapes output directory: {relative_path}"
                    )
                items.append(DownloadItem(
                    url=fi.url, dest=dest, size=fi.size,
                    hash_type=fi.hash_type, hash_value=fi.hash_value,
                ))
            delivered = download_files(
                items, self.session, workers, show_progress,
                verify=verify, force=True, locks=self._file_locks,
            )
        else:
            zips_dir = self.zip_cache / platform
            packs = self._group_japan(files, zips_dir, verify)
            zip_root = zips_dir.resolve()
            for name in packs:
                if not (zips_dir / name).resolve().is_relative_to(zip_root):
                    raise ValueError(f"Japan pack destination escapes zip cache: {name}")
            self._fetch_japan_zips(packs, zips_dir, verify, workers, show_progress)
            delivered = self._extract_japan(
                packs, zips_dir, out, with_path=with_path, overwrite=True,
            )

        total = sum(path.stat().st_size for path in delivered if path.exists())
        return DownloadResult(files=delivered, output_dir=out, total_bytes=total)

    def update(
        self,
        force: bool = False,
        platform="all",
        cache_dir: Path | None = None,
        *,
        server: Server | str | None = None,
    ) -> None:
        """Refresh the file catalog for one or all supported targets.

        When the catalog changes (new version, or a same-version content
        change such as a hotfix), stale caches for that platform are pruned:
        any cached file no longer in the catalog, or whose hash no longer
        matches, is removed; files still valid are kept.

        Args:
            force: Fetch even if the catalog was checked recently.
            platform: A legacy target, a device platform with ``server``, or
                ``"all"`` for all five targets unless scoped by ``server``.
            server: Optional server selector; ``"all"`` includes both servers.
            cache_dir: Extra cache directory to invalidate on a new version
                (e.g. a custom ``get_latest_files`` cache).
        """
        for p in self._resolve_platforms(platform, server=server):
            if self._fetch_platform(p, force):
                self._prune_stale_cache(p, cache_dir)

    def get_revision(
        self,
        platform: Platform | str,
        *,
        server: Server | str | None = None,
    ) -> tuple[str, datetime] | None:
        """Return the stored catalog revision of one target.

        Save the returned ``hash`` when you read the catalog; if a later call
        returns a different ``hash``, the catalog has changed since. ``changed_at``
        is when this client's database last saw the content change.

        Args:
            platform: A composite target such as ``"global-ios"``, or a device
                platform with ``server``.
            server: Server of a bare device ``platform``.

        Returns:
            ``(hash, changed_at)``, or None if no catalog has been stored yet.
        """
        return get_revision(self.db_path, self._single_target(platform, server))

    def get_version(
        self,
        platform: Platform | str,
        *,
        server: Server | str | None = None,
    ) -> str | None:
        """Return the stored catalog version of one target.

        This reads the local database and does not fetch. A same-version change
        such as a hotfix keeps the version; use :meth:`get_revision` to detect it.

        Args:
            platform: A composite target such as ``"global-ios"``, or a device
                platform with ``server``.
            server: Server of a bare device ``platform``.

        Returns:
            The game version of the stored catalog, or None if no catalog has
            been stored yet.
        """
        return get_stored_version(self.db_path, self._single_target(platform, server))

    def clean(
        self,
        platform="all",
        cache_dir: Path | None = None,
        *,
        server: Server | str | None = None,
    ) -> None:
        """Remove cached files and catalog rows for one or all targets.

        Clears the zip cache, the default download cache, the catalog rows (and
        version record), and ``cache_dir`` if given.

        Args:
            platform: A legacy target, a device platform with ``server``, or
                ``"all"`` for all five targets unless scoped by ``server``.
            server: Optional server selector; ``"all"`` includes both servers.
            cache_dir: Extra cache directory to clear too.
        """
        for p in self._resolve_platforms(platform, server=server):
            self._invalidate(p, cache_dir)
            clear_platform_db(self.db_path, p)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _validate_platform(
        self,
        platform: Platform | str,
        *,
        server: Server | str | None = None,
    ) -> str:
        """Return one validated composite target for internal use."""
        return normalize_target(platform, server=server)

    def _validate_composite_target(self, target: str) -> str:
        """Validate a composite key such as ``global-ios`` (e.g. ``FileInfo.platform``)."""
        server, platform = split_target(target)
        return normalize_target(platform.value, server=server.value)

    def _single_target(
        self,
        platform: Platform | str,
        server: Server | str | None,
    ) -> str:
        """Composite key from either a composite target or a server/platform pair."""
        if server is None:
            return self._validate_composite_target(platform)
        return self._validate_platform(platform, server=server)

    def _records_target(self, files: list[FileInfo]) -> str:
        """The single target of a non-empty list of records."""
        targets = [self._validate_composite_target(fi.platform) for fi in files]
        if any(target != targets[0] for target in targets[1:]):
            raise ValueError("All FileInfo records must belong to one target")
        return targets[0]

    def _current_records(self, target: str, files: list[FileInfo]) -> list[FileInfo]:
        """The current catalog's records for the selected ``files``.

        Only what was selected is loaded, not the whole catalog. Records no
        longer in it are skipped with a warning.
        """
        if split_target(target)[0] is Server.GLOBAL:
            requested_paths = set()
            for fi in files:
                if fi.path is None:
                    raise ValueError("Global FileInfo is missing its catalog path")
                requested_paths.add(fi.path)
            matches = [
                self._global_record(target, row)
                for row in get_game_files_by_path(
                    self.db_path, get_table_name(target), requested_paths,
                )
            ]
            catalog_paths = {fi.path for fi in matches}
            missing_records = [fi for fi in files if fi.path not in catalog_paths]
        else:
            requested_names = {fi.name for fi in files}
            matches = find_japan_names(self.db_path, target, requested_names)
            catalog_names = {fi.name for fi in matches}
            missing_records = [fi for fi in files if fi.name not in catalog_names]
        if missing_records:
            logger.warning(
                "Skipped %d FileInfo record(s) absent from the current %s catalog",
                len(missing_records), target,
            )
        return matches

    @staticmethod
    def _global_items(matches: list[FileInfo], platform_cache: Path) -> list[DownloadItem]:
        """Download items placing Global ``matches`` under ``platform_cache``."""
        cache_root = platform_cache.resolve()

        def cache_destination(path: str) -> Path:
            dest = platform_cache / path
            if not dest.resolve().is_relative_to(cache_root):
                raise ValueError(f"Catalog path escapes cache directory: {path}")
            return dest

        return [
            DownloadItem(
                url=fi.url, dest=cache_destination(fi.path), size=fi.size,
                hash_type=fi.hash_type, hash_value=fi.hash_value,
            )
            for fi in matches
        ]

    def _pending_downloads(
        self, target: str, matches: list[FileInfo], cache_dir: Path, verify: VerifyMethod,
    ) -> dict[Path, int]:
        """``destination -> bytes`` of each game file or pack not yet cached."""
        if split_target(target)[0] is Server.GLOBAL:
            wanted = [
                (item.dest, item.size)
                for item in self._global_items(matches, cache_dir / target)
            ]
        else:
            zips_dir = self.zip_cache / target
            packs = self._group_japan(matches, zips_dir, verify)
            wanted = [(zips_dir / name, pack.size) for name, (pack, _) in packs.items()]
        return {
            dest: size for dest, size in wanted
            if not _is_cached(dest, size, verify)
        }

    def get_maintenance_end(self, server: Server | str) -> datetime | None:
        """When the maintenance that ``server`` is under right now ends (UTC).

        Asks the game on every call, so use it after something failed:
        `get_latest_files` only raises when it got none of the files, and that
        error already carries the answer as ``maintenance_until``.

        Returns:
            The announced end, or None if there is no maintenance or it can't be
            confirmed. Always None for Global, which has no known announcement.

        Raises:
            ValueError: If ``server`` is not a server.
        """
        if Server(server) is not Server.JAPAN:
            return None
        cached = get_cached_japan_api_url(self.db_path)
        return japan_maintenance_end(self.session, server_info_url=cached[1] if cached else None)

    def _resolve_platforms(
        self,
        platform,
        *,
        server: Server | str | None = None,
    ) -> list[str]:
        """Expand and validate one bulk server/platform selection."""
        return resolve_targets(platform, server=server)

    def _fetch_platform(
        self, platform: str, force: bool, progress: ProgressReporter | None = None,
    ) -> bool:
        """Refresh one validated target and report whether its catalog changed."""
        target_server, _device = split_target(platform)
        if target_server is Server.GLOBAL:
            return fetch_global(self.session, self.db_path, force, target=platform)
        results = fetch_japan_servers(
            self.session, self.db_path, force, requested_targets=[platform],
            temp_dir=self.data_dir / "tmp", **_forward(progress),
        )
        return bool(results.get(platform))

    def _ensure_fresh(
        self,
        platform: str,
        cache_dir: Path | None = None,
        background: bool = False,
        progress: ProgressReporter | None = None,
    ) -> None:
        """Refresh the catalog if due, pruning caches on a catalog change."""
        if background:
            self._ensure_fresh_background(platform, cache_dir)
            return
        if progress is not None:
            progress.stage(DownloadStage.CHECKING_CATALOG)
        if self._fetch_platform(platform, force=False, **_forward(progress)):
            if progress is not None and self._has_cached_files(platform, cache_dir):
                progress.stage(DownloadStage.CLEANING_CACHE)
            self._prune_stale_cache(platform, cache_dir)

    def _has_cached_files(self, platform: str, cache_dir: Path | None) -> bool:
        """Whether pruning ``platform`` has any cached file to look at."""
        roots = [self.zip_cache, self.data_dir / "download_cache"]
        if cache_dir is not None:
            roots.append(Path(cache_dir))
        return any(
            entry.is_file()
            for root in roots
            for entry in (root / platform).rglob("*")
        )

    def _ensure_fresh_background(self, platform: str, cache_dir: Path | None = None) -> None:
        """Refresh the catalog on a daemon thread; returns immediately.

        Skips starting a new thread if a refresh for ``platform`` is already
        in flight, so repeated calls don't pile up redundant fetches.
        """
        lock = self._update_locks[platform]
        if not lock.acquire(blocking=False):
            return

        def run() -> None:
            try:
                if self._fetch_platform(platform, force=False):
                    self._prune_stale_cache(platform, cache_dir)
            except Exception:
                logger.exception(f"Background catalog update failed for {platform}")
            finally:
                lock.release()

        threading.Thread(target=run, name=f"bagfd-update-{platform}", daemon=True).start()

    def _invalidate(self, platform: str, cache_dir: Path | None = None) -> None:
        """Clear cached files for ``platform`` across all cache locations.

        Blanket clear — used by `clean()`, which drops the catalog rows right
        after, so there's nothing to diff against. Catalog-refresh paths use
        `_prune_stale_cache` instead, which keeps files still valid.
        """
        clear_cache_for_platform(self.zip_cache, platform, self._file_locks)
        clear_cache_for_platform(self.data_dir / "download_cache", platform, self._file_locks)
        if cache_dir is not None:
            clear_cache_for_platform(Path(cache_dir), platform, self._file_locks)

    def _valid_hashes(self, table_name: str) -> dict[str, tuple[str, str]]:
        """Map catalog-relative path -> (hash_type, hash_value) from current rows.

        Args:
            table_name: Catalog table to read.
        """
        return get_file_hashes(self.db_path, table_name)

    def _prune_stale_cache(self, platform: str, cache_dir: Path | None = None) -> None:
        """Prune caches after a catalog change, keeping files still valid.

        Global / Japan zip packs are hash-verified against the current catalog
        row for their path — a file whose hash still matches survives. Japan's
        extracted individual files aren't catalog-tracked on their own (only
        the pack they came from is), and re-extracting from an already-valid
        zip is cheap, so that tier is cleared outright instead.
        """
        table_name = get_table_name(platform)
        target_server, _device = split_target(platform)
        if target_server is Server.GLOBAL:
            valid = self._valid_hashes(table_name)
            prune_stale_cache(self.data_dir / "download_cache", platform, valid, self._file_locks)
            if cache_dir is not None:
                prune_stale_cache(Path(cache_dir), platform, valid, self._file_locks)
            return

        valid = self._valid_hashes(table_name)
        prune_stale_cache(self.zip_cache, platform, valid, self._file_locks)
        clear_cache_for_platform(self.data_dir / "download_cache", platform, self._file_locks)
        if cache_dir is not None:
            clear_cache_for_platform(Path(cache_dir), platform, self._file_locks)

    @staticmethod
    def _global_record(platform: str, row: tuple) -> FileInfo:
        """Build the `FileInfo` of one Global catalog row."""
        path, url, hash_type, hash_value, size, _bundle = row
        return FileInfo(
            name=path.split('/')[-1], platform=platform, path=path, url=url,
            hash_type=hash_type, hash_value=hash_value, size=size, pack=None,
        )

    @staticmethod
    def _query_filters(
        pattern: str | list[str] | list[FileFilter],
        filter_method: FilterMethod,
        match_case: bool,
    ) -> list[FileFilter]:
        """The filters `query()` searches with, validating its arguments."""
        if isinstance(pattern, str):
            return [FileFilter(pattern, filter_method, match_case)]
        if isinstance(pattern, list):
            if all(isinstance(item, str) for item in pattern):
                return [FileFilter(item, filter_method, match_case) for item in pattern]
            if all(isinstance(item, FileFilter) for item in pattern):
                if filter_method != FilterMethod.AUTO or match_case:
                    raise ValueError(
                        "filter_method and match_case can't be combined with "
                        "FileFilter objects; set them on each FileFilter"
                    )
                return list(pattern)
        raise TypeError(
            "pattern must be a string, a list of strings, or a list of FileFilter objects"
        )

    def _query_platform(
        self, filters: list[FileFilter], platform: str, limit: FileLimit | None = None,
    ) -> list[FileInfo]:
        """Records of ``platform`` matching any of ``filters``, in catalog order."""
        return search_catalog(self.db_path, platform, filters, limit)

    def _group_japan(
        self,
        matches: list[FileInfo],
        zips_dir: Path | None = None,
        verify: VerifyMethod = VerifyMethod.HASH,
    ) -> dict[str, tuple[PackInfo, set[str]]]:
        """Group matched Japan files by the single pack to fetch each from.

        The same bundle can appear in several packs (e.g. a FullPatch and an
        UpdatePatch). Since the filename embeds a content hash, identical names
        mean identical bytes — so each bundle is assigned to exactly one pack,
        which prevents duplicate paths in the result. With ``verify=HASH``, a
        pack already in ``zips_dir`` is preferred. Otherwise, and among cached
        packs, the smallest wins, which avoids downloading a large pack for a
        file covered by a small one. ``SIZE`` and ``NONE`` never prefer cached
        packs: they don't check a pack's content, and a broken pack without
        metadata could not be replaced.

        Returns a map of ``pack_name -> (PackInfo, {matched member names})``.
        """
        prefer_cached = zips_dir is not None and verify == VerifyMethod.HASH
        zip_root = zips_dir.resolve() if prefer_cached else None
        cached: dict[str, bool] = {}

        def needs_download(fi: FileInfo) -> bool:
            if not prefer_cached:
                return True
            name = fi.pack.name
            if name not in cached:
                path = zips_dir / name
                # A name escaping the cache is never looked at on disk.
                cached[name] = path.resolve().is_relative_to(zip_root) and _is_cached(
                    path, fi.pack.size, verify,
                )
            return not cached[name]

        packs: dict[str, tuple[PackInfo, set[str]]] = {}
        seen: set[str] = set()
        for fi in sorted(matches, key=lambda f: (needs_download(f), f.pack.size)):
            if fi.name in seen:
                continue
            seen.add(fi.name)
            packs.setdefault(fi.pack.name, (fi.pack, set()))[1].add(fi.name)
        return packs

    def _fetch_japan_zips(
        self,
        packs: dict[str, tuple[PackInfo, set[str]]],
        zips_dir: Path,
        verify: VerifyMethod,
        workers: int,
        show_progress: bool,
        progress: ProgressReporter | None = None,
    ) -> None:
        """Ensure the zip pack for each entry in ``packs`` exists in ``zips_dir``."""
        if not packs:
            return
        zips_dir.mkdir(parents=True, exist_ok=True)
        items = [
            DownloadItem(
                url=pk.url, dest=zips_dir / name, size=pk.size,
                hash_type=pk.hash_type, hash_value=pk.hash_value,
                sidecar=meta_path(zips_dir / name),
            )
            for name, (pk, _matched) in packs.items()
        ]
        download_files(
            items, self.session, workers, show_progress, verify=verify,
            locks=self._file_locks, **_forward(progress),
        )

    def _get_japan_cached(
        self,
        packs: dict[str, tuple[PackInfo, set[str]]],
        zips_dir: Path,
        dest_dir: Path,
        verify: VerifyMethod,
        workers: int,
        show_progress: bool,
        progress: ProgressReporter | None = None,
    ) -> list[Path]:
        """Return the matched members in ``dest_dir``, hashing packs only if needed.

        A pack with trusted member metadata is served by checking just the
        requested files, re-extracting any that are missing or fail the check.
        Other packs go through the pack-level check and download first; with
        ``verify=HASH``, a pack that matches its catalog hash gets metadata.
        """
        results: dict[str, list[Path]] = {}
        pending: dict[str, tuple[PackInfo, set[str]]] = {}
        for name, entry in packs.items():
            paths = self._deliver_from_metadata(
                name, entry, zips_dir, dest_dir, verify, **_forward(progress),
            )
            if paths is None:
                pending[name] = entry
            else:
                results[name] = paths

        if pending:
            to_fetch = pending
            if verify == VerifyMethod.HASH:
                recorded = self._record_zip_metadata(
                    pending, zips_dir, workers, **_forward(progress),
                )
                to_fetch = {n: e for n, e in pending.items() if n not in recorded}
            self._fetch_japan_zips(
                to_fetch, zips_dir, verify, workers, show_progress, **_forward(progress),
            )
            if verify == VerifyMethod.HASH:
                self._record_zip_metadata(
                    to_fetch, zips_dir, workers, **_forward(progress),
                )
            for name, entry in pending.items():
                paths = self._deliver_from_metadata(
                    name, entry, zips_dir, dest_dir, verify, **_forward(progress),
                )
                if paths is None:
                    paths = self._extract_japan(
                        {name: entry}, zips_dir, dest_dir, with_path=True,
                        overwrite=False, **_forward(progress),
                    )
                results[name] = paths

        return [path for name in packs for path in results[name]]

    def _record_zip_metadata(
        self,
        packs: dict[str, tuple[PackInfo, set[str]]],
        zips_dir: Path,
        workers: int,
        progress: ProgressReporter | None = None,
    ) -> set[str]:
        """Hash the cached packs; write metadata for those matching the catalog.

        Returns:
            Names of the packs that matched.
        """
        def record(name: str) -> bool:
            pack = packs[name][0]
            zip_path = zips_dir / name
            with self._file_locks.lock(zip_path):
                # Checked under the lock: prune or clean() may delete the pack.
                try:
                    if progress is not None and zip_path.is_file():
                        progress.verifying()
                    matches = zip_path.is_file() and _hash_matches(
                        zip_path, pack.hash_type, pack.hash_value,
                    )
                except OSError as exc:
                    logger.warning("Could not read %s: %s", name, exc)
                    matches = False
                if not matches:
                    discard_meta(zip_path)
                    return False
                write_meta(zip_path, pack.hash_type, pack.hash_value)
            return True

        if not packs:
            return set()
        names = list(packs)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            return {name for name, ok in zip(names, executor.map(record, names)) if ok}

    def _deliver_from_metadata(
        self,
        name: str,
        entry: tuple[PackInfo, set[str]],
        zips_dir: Path,
        dest_dir: Path,
        verify: VerifyMethod,
        progress: ProgressReporter | None = None,
    ) -> list[Path] | None:
        """Serve one pack's matched members using its metadata.

        Returns:
            The member paths, or None if the pack has no trusted metadata or a
            member could not be re-extracted correctly from it.
        """
        pack, matched = entry
        zip_path = zips_dir / name
        if not zip_path.is_file():
            return None
        dest_root = dest_dir.resolve()
        with self._file_locks.lock(zip_path):
            members = load_meta(zip_path, pack.hash_type, pack.hash_value)
            if members is None:
                return None
            delivered: list[Path] = []
            damaged: list[tuple[str, Path]] = []
            for member, (size, crc) in members.items():
                if member not in matched:
                    continue
                target = _member_target(dest_dir, dest_root, member, with_path=True)
                if target is None:
                    continue
                delivered.append(target)
                if (progress is not None and verify == VerifyMethod.HASH
                        and target.is_file()):
                    progress.verifying()
                if not file_matches(target, size, crc, verify):
                    damaged.append((member, target))
            if not damaged:
                return delivered
            if progress is not None:
                progress.stage(DownloadStage.EXTRACTING)
            try:
                with zipfile.ZipFile(zip_path) as zf:
                    for member, target in damaged:
                        info = zf.getinfo(member)
                        if [info.file_size, info.CRC] != members[member]:
                            raise zipfile.BadZipFile(f"{member} differs from metadata")
                        # The zip's lock is held; a target's lock is only
                        # ever taken inside it. Cache cleanup honours it.
                        with self._file_locks.lock(target):
                            # Reading to the end checks the CRC32 against ``info``.
                            _extract_member(zf, member, target)
            except (zipfile.BadZipFile, zlib.error, EOFError, KeyError) as exc:
                logger.warning(
                    "Could not restore files from %s (%s); replacing the pack",
                    name, exc,
                )
                # Drop every failed copy so none of them can be served later,
                # and the broken pack so SIZE/NONE can't keep reusing it.
                for _member, target in damaged:
                    target.unlink(missing_ok=True)
                discard_meta(zip_path)
                try:
                    zip_path.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning("Could not remove %s: %s", name, error)
                return None
            return delivered

    def _extract_japan(
        self,
        packs: dict[str, tuple[PackInfo, set[str]]],
        zips_dir: Path,
        dest_dir: Path,
        with_path: bool,
        overwrite: bool,
        progress: ProgressReporter | None = None,
    ) -> list[Path]:
        """Extract matched members from cached zips into ``dest_dir``.

        Args:
            packs: Output of `_group_japan`.
            zips_dir: Directory holding the cached zip packs.
            dest_dir: Where extracted members are written.
            with_path: Keep each member's path inside the zip; otherwise flatten
                to its basename.
            overwrite: Re-extract even if the target already exists.

        Returns:
            Paths of the extracted (or already-present) member files.
        """
        dest_root = dest_dir.resolve()
        delivered: list[Path] = []
        for name, (_pk, matched) in packs.items():
            zip_path = zips_dir / name
            if not zip_path.exists():
                continue
            # Hold the same per-file lock used for downloading so we never read a
            # zip another client/thread is still writing (the WinError 32 path).
            with self._file_locks.lock(zip_path), zipfile.ZipFile(zip_path, 'r') as zf:
                for member in zf.namelist():
                    if member not in matched:
                        continue
                    target = _member_target(dest_dir, dest_root, member, with_path)
                    if target is None:
                        continue
                    if not overwrite and target.exists():
                        delivered.append(target)
                        continue
                    if progress is not None:
                        progress.stage(DownloadStage.EXTRACTING)
                    with self._file_locks.lock(target):
                        _extract_member(zf, member, target)
                    delivered.append(target)
        return delivered
