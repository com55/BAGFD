"""
Database operations for Blue Archive game files.
"""

import hashlib
import json
import sqlite3
import logging
import shutil
from pathlib import Path
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Iterable, Optional, Dict, Tuple

from .downloader import _hash_matches, lock_target
from .zipmeta import META_SUFFIX, load_meta

if TYPE_CHECKING:
    from .downloader import PathLockManager

logger = logging.getLogger(__name__)

VALID_TABLE_NAMES = {
    "global_android",
    "global_ios",
    "japan_android",
    "japan_ios",
    "japan_windows",
}

JAPAN_TABLE_NAMES = {"japan_android", "japan_ios", "japan_windows"}

# Tables written by the pre-normalization release. Their presence in an
# existing database marks it as an old catalog to rebuild — including when a
# rollback left them behind. Names are spelled out on purpose: a wildcard could
# catch unrelated tables in the same file.
LEGACY_TABLES = (
    "global_android",
    "global_ios",
    "japan_android",
    "japan_ios",
    "japan_windows",
    "versions",
    "catalog_revision",
)

CATALOG_TABLES = (
    "global_android_files",
    "global_ios_files",
    "japan_android_packs",
    "japan_android_bundles",
    "japan_ios_packs",
    "japan_ios_bundles",
    "japan_windows_packs",
    "japan_windows_bundles",
)

# State tables created alongside the catalog. Dropped with it on a rebuild:
# `target_versions` would otherwise report "checked recently" for an empty
# catalog (returning []) and `revisions` would describe rows that no longer
# exist. `japan_api_cache` is not catalog data and needs a full bootstrap to
# recreate, so it is kept across a rebuild.
REBUILD_TABLES = CATALOG_TABLES + ("target_versions", "revisions")


def _connect(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite connection tuned for frequent, concurrent-ish access.

    Enables WAL journaling (better read/write concurrency, fewer "database is
    locked" errors) and a busy timeout so writers wait briefly instead of
    failing immediately. WAL is persisted in the database file, so setting it
    on every connection is a cheap no-op after the first time.
    """
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _validate_table_name(table_name: str) -> None:
    """Validate table name to prevent SQL injection.

    Args:
        table_name: Table name to validate.

    Raises:
        ValueError: If table name is not in the whitelist.
    """
    if table_name not in VALID_TABLE_NAMES:
        raise ValueError(f"Invalid table name: {table_name}")


def _existing_tables(cursor: sqlite3.Cursor) -> set[str]:
    return {
        row[0]
        for row in cursor.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def _needs_rebuild(cursor: sqlite3.Cursor) -> bool:
    """Whether the schema must be dropped and recreated.

    A database needs a rebuild when it still holds any legacy table (an old
    release, or a rollback that recreated one) or is missing any table the new
    schema owns — catalog or state (spec §4). A fully migrated database is left
    untouched.
    """
    existing = _existing_tables(cursor)
    return bool(existing & set(LEGACY_TABLES)) or not set(REBUILD_TABLES) <= existing


def init_database(db_path: Path) -> None:
    """Create or rebuild the catalog schema.

    The catalog is stored normalized (spec §3). A database written by an older
    release is rebuilt in place from scratch — catalog rows are not migrated —
    and refetched from the network on first use. ``japan_api_cache`` survives,
    since it is not catalog data.

    Never asks for a write lock on an up-to-date database: constructing a
    client in a loop must not wait behind a catalog save.

    Args:
        db_path: Path to the SQLite database file.
    """
    # Read-only pre-check: an up-to-date database is left untouched and no
    # write lock is ever requested, so a concurrent catalog save can't make
    # client construction wait out the busy timeout.
    conn = sqlite3.connect(db_path)
    try:
        up_to_date = not _needs_rebuild(conn.cursor())
    finally:
        conn.close()
    if up_to_date:
        return

    # auto_vacuum is baked into the database header at creation, so it must be
    # set before anything else writes the header (incl. switching to WAL) and
    # before any table exists.
    conn = sqlite3.connect(db_path, timeout=5)
    try:
        conn.execute("PRAGMA auto_vacuum=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        # Serialize with other processes opening the same old database, then
        # re-check inside the lock: the first of them may have rebuilt it.
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _needs_rebuild(conn.cursor()):
                _rebuild_schema(conn.cursor())
                conn.commit()
            else:
                conn.rollback()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()


def _rebuild_schema(cursor: sqlite3.Cursor) -> None:
    """Drop old/new catalog tables and create the normalized schema.

    Drops the new tables too, not only the legacy ones: after a rollback the
    old release may have pruned the cache against a catalog the stale new rows
    no longer describe, so they can't be trusted either. Everything runs in the
    caller's transaction.
    """
    # The legacy names first, then the new ones (a rollback can leave both).
    for table_name in LEGACY_TABLES + REBUILD_TABLES:
        cursor.execute(f"DROP TABLE IF EXISTS {table_name}")

    for table_name in sorted(VALID_TABLE_NAMES):
        if table_name in JAPAN_TABLE_NAMES:
            cursor.execute(f"""
                CREATE TABLE {table_name}_packs (
                    id INTEGER PRIMARY KEY,
                    path TEXT UNIQUE NOT NULL,
                    url TEXT NOT NULL,
                    hash_type TEXT NOT NULL,
                    hash_value TEXT NOT NULL,
                    size INTEGER NOT NULL
                )
            """)
            cursor.execute(f"""
                CREATE TABLE {table_name}_bundles (
                    pack_id INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    filename_lc TEXT NOT NULL,
                    PRIMARY KEY (pack_id, position)
                )
            """)
            cursor.execute(
                f"CREATE INDEX idx_{table_name}_bundles_filename_lc "
                f"ON {table_name}_bundles (filename_lc)"
            )
        else:
            cursor.execute(f"""
                CREATE TABLE {table_name}_files (
                    path TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    hash_type TEXT NOT NULL,
                    hash_value TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    filename_lc TEXT NOT NULL
                )
            """)
            cursor.execute(
                f"CREATE INDEX idx_{table_name}_files_filename_lc "
                f"ON {table_name}_files (filename_lc)"
            )

    cursor.execute("""
        CREATE TABLE target_versions (
            platform TEXT PRIMARY KEY,
            version TEXT NOT NULL,
            last_check TIMESTAMP NOT NULL,
            last_update TIMESTAMP NOT NULL,
            defer_until TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE revisions (
            table_name TEXT PRIMARY KEY,
            hash TEXT NOT NULL,
            changed_at TIMESTAMP NOT NULL
        )
    """)
    # Not catalog data: dropping it would force a full Japan bootstrap.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS japan_api_cache (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            version TEXT NOT NULL,
            api_url TEXT NOT NULL
        )
    """)


def _catalog_hash(rows: Iterable[tuple]) -> str:
    """Catalog revision hash (spec §5), fed to sha256 line by line.

    ``rows`` must already be ordered by ``path`` (code-point order). Each row is
    one JSON array line ``[path, url, hash_type, hash_value_lower, size]``; a
    Japan row's bundle names follow, one JSON string line each in stored order.
    Row lines start with ``[``, name lines with ``"`` — no ambiguity.

    Lines are hashed as they are produced, so neither the whole catalog nor its
    text is ever held in memory at once.

    The payload must be identical whether built from the fetcher's rows or read
    back from the table (`stored_catalog_hash`).
    """
    digest = hashlib.sha256()
    for path, url, hash_type, hash_value, size, bundle_files in rows:
        digest.update(
            json.dumps(
                [path, url, hash_type, str(hash_value).lower(), size],
                separators=(",", ":"),
            ).encode("utf-8")
        )
        digest.update(b"\n")
        for name in bundle_files or ():
            digest.update(json.dumps(name).encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()


def _stored_catalog_rows(
    cursor: sqlite3.Cursor, table_name: str, *, path_order: bool = False
) -> Iterable[tuple]:
    """Stream ``(path, url, hash_type, hash_value, size, names)`` from a table.

    A Global table has no members, so its sixth field is None. Each Japan
    pack's names arrive in ``position`` order; the cursor stays open, so the
    catalog is never materialized as a list.

    ``path_order=False`` yields rows in *stored* order (Global by ``rowid``,
    Japan by ``id``) — the order `get_game_files` returns, as the old
    unnormalized table did. ``path_order=True`` sorts by ``path`` for the
    revision hash, whose payload is defined in code-point order (spec §5).
    """
    if table_name in JAPAN_TABLE_NAMES:
        # Global's file table has no `id`; its stored order key is `rowid`.
        order = "path" if path_order else "id"
        packs = cursor.execute(
            f"SELECT id, path, url, hash_type, hash_value, size "
            f"FROM {table_name}_packs ORDER BY {order}"
        )
        # A separate cursor: the pack query above is still being iterated.
        bundle_cursor = cursor.connection.cursor()
        bundle_sql = (
            f"SELECT filename FROM {table_name}_bundles WHERE pack_id = ? "
            f"ORDER BY position"
        )
        for pack_id, path, url, hash_type, hash_value, size in packs:
            names = [row[0] for row in bundle_cursor.execute(bundle_sql, (pack_id,))]
            yield path, url, hash_type, hash_value, size, names
    else:
        order = "path" if path_order else "rowid"
        yield from cursor.execute(
            f"SELECT path, url, hash_type, hash_value, size, NULL "
            f"FROM {table_name}_files ORDER BY {order}"
        )


def stored_catalog_hash(db_path: Path, table_name: str) -> str:
    """Revision hash of the catalog currently stored in ``table_name``.

    Computed by streaming the table in path order — one read transaction, so a
    concurrent refresh can't mix two catalog versions — so it equals
    `_catalog_hash` of the rows passed to `save_game_files`. An empty table
    hashes the empty payload.

    Raises:
        ValueError: If table name is invalid.
    """
    _validate_table_name(table_name)
    conn = _connect(db_path)
    try:
        # sqlite3 doesn't open a read transaction for SELECTs by itself, and
        # this reader spans many statements.
        conn.execute("BEGIN")
        cursor = conn.cursor()
        return _catalog_hash(_stored_catalog_rows(cursor, table_name, path_order=True))
    finally:
        conn.close()


def catalog_matches_revision(db_path: Path, table_name: str, files: list) -> bool:
    """Whether ``files`` is exactly what the stored catalog revision describes.

    Lets a fetcher detect an unchanged catalog by hashing the freshly fetched
    rows, instead of loading and comparing the whole stored catalog.

    Raises:
        ValueError: If table name is invalid.
    """
    _validate_table_name(table_name)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT hash FROM revisions WHERE table_name = ?", (table_name,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return False
    return row[0] == _catalog_hash(sorted(files, key=lambda entry: entry[0]))


def get_table_name(platform: str) -> str:
    """Get table name for platform.

    Args:
        platform: Composite platform identifier.

    Returns:
        Database table name for the platform.
    """
    table_map = {
        "global-android": "global_android",
        "global-ios": "global_ios",
        "japan-android": "japan_android",
        "japan-ios": "japan_ios",
        "japan-windows": "japan_windows",
    }
    return table_map.get(platform, "")


def should_check_version(db_path: Path, platform: str, force: bool = False,
                        check_interval: timedelta = timedelta(hours=4)) -> bool:
    """Check if version check is needed.

    Determines whether to fetch a new version based on the last check time
    and the specified check interval.

    Args:
        db_path: Path to the SQLite database.
        platform: Platform identifier.
        force: Force version check regardless of interval.
        check_interval: Minimum time between checks.

    Returns:
        True if version should be checked, False otherwise.
    """
    if force:
        return True

    conn = _connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT last_check, defer_until FROM target_versions WHERE platform = ?", (platform,))
    result = cursor.fetchone()
    conn.close()

    if not result:
        return True

    last_check, defer_until = result
    # A failed catalog fetch parks a short defer window here so we keep serving
    # the cached catalog instead of hammering a server that's down for
    # maintenance. Honour it before the normal interval check.
    if defer_until and datetime.now() < datetime.fromisoformat(defer_until):
        return False

    return datetime.now() - datetime.fromisoformat(last_check) > check_interval


def get_stored_version(db_path: Path, platform: str) -> Optional[str]:
    """Get stored version from database.

    Args:
        db_path: Path to the SQLite database.
        platform: Platform identifier.

    Returns:
        Stored version string, or None if not found.
    """
    conn = _connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT version FROM target_versions WHERE platform = ?", (platform,))
    result = cursor.fetchone()
    conn.close()
    return result[0] if result else None


def update_version(db_path: Path, platform: str, version: str, is_new_version: bool = False) -> None:
    """Update version in database.

    Args:
        db_path: Path to the SQLite database.
        platform: Platform identifier.
        version: New version string.
        is_new_version: Whether this is a new version (updates last_update timestamp).
    """
    now = datetime.now().isoformat()

    conn = _connect(db_path)
    cursor = conn.cursor()

    # INSERT OR REPLACE rewrites the whole row, so an unspecified defer_until
    # resets to NULL — a successful version update naturally clears any pending
    # defer window. Keep defer_until out of the column list to preserve that.
    if is_new_version:
        cursor.execute("""
            INSERT OR REPLACE INTO target_versions (platform, version, last_check, last_update)
            VALUES (?, ?, ?, ?)
        """, (platform, version, now, now))
    else:
        cursor.execute("""
            INSERT OR REPLACE INTO target_versions (platform, version, last_check, last_update)
            VALUES (?, ?, ?, COALESCE((SELECT last_update FROM target_versions WHERE platform = ?), ?))
        """, (platform, version, now, platform, now))

    conn.commit()
    conn.close()


def get_cached_japan_api_url(db_path: Path) -> Optional[Tuple[str, str]]:
    """Get the cached Japan API URL and the version it was extracted for.

    Args:
        db_path: Path to the SQLite database.

    Returns:
        ``(version, api_url)``, or None if nothing is cached yet.
    """
    conn = _connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT version, api_url FROM japan_api_cache WHERE id = 1")
    result = cursor.fetchone()
    conn.close()
    return (result[0], result[1]) if result else None


def set_cached_japan_api_url(db_path: Path, version: str, api_url: str) -> None:
    """Cache the Japan API URL extracted from the XAPK for ``version``.

    Args:
        db_path: Path to the SQLite database.
        version: App version the API URL was extracted from.
        api_url: Decrypted API URL.
    """
    conn = _connect(db_path)
    cursor = conn.cursor()
    cursor.execute("""
        INSERT OR REPLACE INTO japan_api_cache (id, version, api_url)
        VALUES (1, ?, ?)
    """, (version, api_url))
    conn.commit()
    conn.close()


def set_defer(db_path: Path, platform: str, until: datetime) -> None:
    """Defer ``platform``'s next version check until ``until``.

    Stamps ``defer_until`` on the existing version row so `should_check_version`
    keeps serving the cached catalog through a transient outage instead of
    re-fetching. No-op if the platform has no row yet — a platform that has
    never been fetched has no stale catalog to fall back on.

    Args:
        db_path: Path to the SQLite database.
        platform: Platform identifier.
        until: Wall-clock time to keep deferring until.
    """
    conn = _connect(db_path)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE target_versions SET defer_until = ? WHERE platform = ?",
        (until.isoformat(), platform),
    )
    conn.commit()
    conn.close()


def clear_defer(db_path: Path, platform: str) -> None:
    """Clear any active defer window for ``platform``.

    Args:
        db_path: Path to the SQLite database.
        platform: Platform identifier.
    """
    conn = _connect(db_path)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE target_versions SET defer_until = NULL WHERE platform = ?",
        (platform,),
    )
    conn.commit()
    conn.close()


def clear_cache_for_platform(
    cache_dir: Path, platform: str, locks: "PathLockManager | None" = None
) -> None:
    """Clear a platform's cached files, without touching ``cache_dir`` itself.

    Removes everything inside ``cache_dir/<platform>/`` only. ``cache_dir`` is
    left alone since it may hold unrelated files or other platforms' folders.

    Args:
        cache_dir: Base cache directory path.
        platform: Platform identifier.
        locks: Optional `PathLockManager`. When given, each cached file is
            removed only if its per-file lock can be taken without blocking, so
            a file another client/thread is currently downloading or extracting
            is skipped (and reclaimed on a later pass) instead of being deleted
            mid-use — which on Windows raises ``WinError 32``.
    """
    platform_cache = cache_dir / platform
    if not platform_cache.exists():
        return
    for entry in sorted(platform_cache.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if entry.is_dir() and not entry.is_symlink():
            try:
                entry.rmdir()
            except OSError:
                pass  # A locked file may still be inside.
        else:
            _remove_cache_entry(entry, locks)
    logger.info(f"Cache cleared: {platform}")


def prune_stale_cache(
    cache_dir: Path,
    platform: str,
    valid_hashes: Dict[str, Tuple[str, str]],
    locks: "PathLockManager | None" = None,
) -> None:
    """Remove cached files under ``cache_dir/<platform>/`` no longer valid.

    Unlike `clear_cache_for_platform` (which wipes everything), this keeps any
    cached file whose relative path is still in ``valid_hashes`` *and* whose on-disk
    hash still matches — so a catalog refresh only evicts the files that
    actually changed or dropped out, not the whole cache. A ZIP pack with
    trusted member metadata for its current hash is kept without re-hashing;
    metadata is removed together with its pack.

    Args:
        cache_dir: Base cache directory path.
        platform: Platform identifier.
        valid_hashes: Map of catalog-relative path -> (hash_type, hash_value) built
            from the current catalog rows.
        locks: Optional `PathLockManager`, passed through to skip files
            another client/thread currently holds (see `clear_cache_for_platform`).
    """
    platform_cache = cache_dir / platform
    if not platform_cache.exists():
        return
    for entry in sorted(platform_cache.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if entry.is_symlink():
            _remove_cache_entry(entry, locks)
        elif entry.is_file():
            key = entry.relative_to(platform_cache).as_posix()
            if entry.name.endswith(META_SUFFIX) and key not in valid_hashes:
                continue  # Handled below, once the packs have been decided.
            _prune_cache_entry(entry, valid_hashes.get(key), locks)
        elif entry.is_dir():
            try:
                entry.rmdir()
            except OSError:
                pass  # Keep directories containing valid or locked files.
    for sidecar in platform_cache.rglob(f"*{META_SUFFIX}"):
        if sidecar.is_file() and not sidecar.with_name(
            sidecar.name[: -len(META_SUFFIX)]
        ).exists():
            _remove_cache_entry(sidecar, locks)


def _is_current(entry: Path, valid: Optional[Tuple[str, str]]) -> bool:
    """Whether ``entry`` still has the content the catalog lists for it."""
    if valid is None:
        return False
    return load_meta(entry, *valid) is not None or _hash_matches(entry, *valid)


def _prune_cache_entry(
    entry: Path, valid: Optional[Tuple[str, str]], locks: "PathLockManager | None"
) -> None:
    """Delete ``entry`` unless it's still listed in the catalog with a matching hash.

    Hashing happens inside the same lock used for deletion, so a file a
    downloader is actively writing is skipped rather than hashed mid-write.
    """
    if locks is not None:
        with locks.try_lock(lock_target(entry)) as acquired:
            if not acquired:
                logger.debug(f"Skipped in-use cache file: {entry.name}")
                return
            if not _is_current(entry, valid):
                _delete_cache_entry(entry)
    elif not _is_current(entry, valid):
        _delete_cache_entry(entry)


def _remove_cache_entry(entry: Path, locks: "PathLockManager | None") -> None:
    """Delete one cache entry, guarded by ``locks`` and tolerant of in-use files."""
    if locks is not None and entry.is_file():
        with locks.try_lock(lock_target(entry)) as acquired:
            if not acquired:
                logger.debug(f"Skipped in-use cache file: {entry.name}")
                return
            _delete_cache_entry(entry)
    else:
        _delete_cache_entry(entry)


def _delete_cache_entry(entry: Path) -> None:
    """Remove a file or directory, logging instead of raising if it's in use."""
    try:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    except OSError as e:
        logger.warning(f"Could not remove cache entry {entry.name}: {e}")


def save_game_files(db_path: Path, table_name: str, files: list) -> None:
    """Replace a platform's catalog and its revision in one transaction.

    Does nothing when the new revision hash equals the stored one: an unchanged
    catalog writes no rows and ``changed_at`` does not move. The stored order
    is the order of ``files`` (Global by ``rowid``, Japan by pack ``id``).

    Args:
        db_path: Path to the SQLite database.
        table_name: Logical catalog table (``global_android``, ``japan_windows``, …).
        files: ``(path, url, hash_type, hash_value, size, bundle_files)`` tuples.
            ``bundle_files`` is the pack's member names as ``list[str]`` for
            Japan and ``None`` for Global.

    Raises:
        ValueError: If table name is invalid.
    """
    _validate_table_name(table_name)
    conn = _connect(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            _write_catalog(cursor, table_name, files)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()


def _write_catalog(cursor: sqlite3.Cursor, table_name: str, files: list) -> None:
    """Replace the catalog rows and revision within the caller's transaction."""
    new_hash = _catalog_hash(sorted(files, key=lambda entry: entry[0]))
    # `changed_at` only moves when the content fingerprint actually changes.
    # An unchanged catalog writes no rows at all (spec: no rewrite, no prune),
    # so the hash alone decides and `changed_at` is not read here.
    row = cursor.execute(
        "SELECT hash FROM revisions WHERE table_name = ?", (table_name,)
    ).fetchone()
    if row is not None and row[0] == new_hash:
        return

    if table_name in JAPAN_TABLE_NAMES:
        cursor.execute(f"DELETE FROM {table_name}_bundles")
        cursor.execute(f"DELETE FROM {table_name}_packs")
        for path, url, hash_type, hash_value, size, bundle_files in files:
            cursor.execute(
                f"INSERT INTO {table_name}_packs "
                "(path, url, hash_type, hash_value, size) VALUES (?, ?, ?, ?, ?)",
                (path, url, hash_type, hash_value, size),
            )
            pack_id = cursor.lastrowid
            cursor.executemany(
                f"INSERT INTO {table_name}_bundles "
                "(pack_id, position, filename, filename_lc) VALUES (?, ?, ?, ?)",
                [
                    (pack_id, position, name, name.lower())
                    for position, name in enumerate(bundle_files or ())
                ],
            )
    else:
        cursor.execute(f"DELETE FROM {table_name}_files")

        def global_rows():
            """One row at a time: the catalog is never a second full list."""
            for path, url, hash_type, hash_value, size, _members in files:
                filename = path.split("/")[-1]
                yield (
                    path, url, hash_type, hash_value, size,
                    filename, filename.lower(),
                )

        cursor.executemany(
            f"INSERT INTO {table_name}_files "
            "(path, url, hash_type, hash_value, size, filename, filename_lc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            global_rows(),
        )

    cursor.execute(
        "INSERT OR REPLACE INTO revisions (table_name, hash, changed_at) "
        "VALUES (?, ?, ?)",
        (table_name, new_hash, datetime.now().isoformat()),
    )


def clear_platform_db(db_path: Path, platform: str) -> None:
    """Clear all DB entries for a platform (catalog rows + version record).

    Raises:
        ValueError: If table name lookup fails.
    """
    table_name = get_table_name(platform)
    if not table_name:
        raise ValueError(f"Unknown platform: {platform}")
    _validate_table_name(table_name)
    conn = _connect(db_path)
    cursor = conn.cursor()
    if table_name in JAPAN_TABLE_NAMES:
        cursor.execute(f"DELETE FROM {table_name}_bundles")
        cursor.execute(f"DELETE FROM {table_name}_packs")
    else:
        cursor.execute(f"DELETE FROM {table_name}_files")
    cursor.execute("DELETE FROM target_versions WHERE platform = ?", (platform,))
    cursor.execute("DELETE FROM revisions WHERE table_name = ?", (table_name,))
    conn.commit()
    conn.close()
    logger.info(f"DB cleared: {platform}")


def get_game_files(db_path: Path, table_name: str) -> list:
    """Get all game files from database, in stored order.

    Internal reader kept for tests: returns rows shaped like `save_game_files`
    input (Global's sixth field is None, Japan's is a ``list[str]``), in the
    order they were saved — Global by ``rowid``, Japan by pack ``id`` and
    member ``position``. The real query paths use SQL instead of loading the
    whole table.

    All rows come from one read transaction, so a catalog refresh that commits
    mid-read can't mix two versions.

    Args:
        db_path: Path to the SQLite database.
        table_name: Source table name.

    Returns:
        List of file entries (tuples of (path, url, hash_type, hash_value, size, bundle_files)).

    Raises:
        ValueError: If table name is invalid.
    """
    _validate_table_name(table_name)
    conn = _connect(db_path)
    try:
        # sqlite3 doesn't open a read transaction for SELECTs by itself, and
        # this reader spans many statements (Japan: one per pack).
        conn.execute("BEGIN")
        return list(_stored_catalog_rows(conn.cursor(), table_name))
    finally:
        conn.close()


def get_game_files_by_path(db_path: Path, table_name: str, paths: set[str]) -> list:
    """Get only the rows whose ``path`` is in ``paths``.

    Global tables only (``global_android``, ``global_ios``): it reads
    ``<table>_files`` by path. A Japan table raises `ValueError`.

    Uses the primary key, so the rest of the catalog is never loaded.

    Returns:
        Entries shaped like `get_game_files`; unknown paths are simply absent.

    Raises:
        ValueError: If table name is invalid, or names a Japan table.
    """
    _validate_table_name(table_name)
    if table_name in JAPAN_TABLE_NAMES:
        raise ValueError(
            f"get_game_files_by_path supports Global tables only, not {table_name!r}"
        )
    wanted = sorted(paths)
    conn = _connect(db_path)
    try:
        # One read transaction, so a catalog refresh between chunks can't mix
        # two versions. sqlite3 doesn't open one for SELECTs by itself.
        conn.execute("BEGIN")
        cursor = conn.cursor()
        results: list = []
        # Older SQLite builds allow at most 999 parameters per statement.
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            cursor.execute(
                f"SELECT path, url, hash_type, hash_value, size "
                f"FROM {table_name}_files WHERE path IN ({','.join('?' * len(chunk))})",
                chunk,
            )
            results.extend(row + (None,) for row in cursor.fetchall())
        return results
    finally:
        conn.close()


def get_file_hashes(db_path: Path, table_name: str) -> Dict[str, Tuple[str, str]]:
    """Map catalog-relative path -> (hash_type, hash_value) for cache pruning.

    Reads only the three needed columns; Japan's packs are the tracked files.

    Raises:
        ValueError: If table name is invalid.
    """
    _validate_table_name(table_name)
    source = f"{table_name}_packs" if table_name in JAPAN_TABLE_NAMES else f"{table_name}_files"
    conn = _connect(db_path)
    try:
        return {
            path: (hash_type, hash_value)
            for path, hash_type, hash_value in conn.execute(
                f"SELECT path, hash_type, hash_value FROM {source}"
            )
        }
    finally:
        conn.close()


def get_revision(db_path: Path, platform: str) -> Optional[Tuple[str, datetime]]:
    """Get the catalog revision of a platform.

    Args:
        db_path: Path to the SQLite database.
        platform: Platform key (e.g. ``"global-android"``).

    Returns:
        ``(hash, changed_at)``, or None if no catalog has been stored yet.
        Compare ``hash`` with the value saved earlier to detect a change.

    Raises:
        ValueError: If the platform is unknown.
    """
    table_name = get_table_name(platform)
    if not table_name:
        raise ValueError(f"Unknown platform: {platform}")
    conn = _connect(db_path)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT hash, changed_at FROM revisions WHERE table_name = ?",
        (table_name,),
    )
    row = cursor.fetchone()
    conn.close()
    if row is None:
        return None
    return row[0], datetime.fromisoformat(row[1])
