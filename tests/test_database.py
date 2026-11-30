"""
Unit tests for bagfd.database — no network required.
"""
import hashlib
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from bagfd import database as bagfd_database
from bagfd.database import (
    catalog_matches_revision,
    clear_defer,
    clear_platform_db,
    get_file_hashes,
    get_game_files,
    get_game_files_by_path,
    get_revision,
    get_stored_version,
    get_table_name,
    init_database,
    save_game_files,
    set_defer,
    should_check_version,
    stored_catalog_hash,
    update_version,
)
from bagfd.enums import Platform

TARGETS = (
    "global-android",
    "global-ios",
    "japan-android",
    "japan-ios",
    "japan-windows",
)

# New normalized tables (spec §3) — plus the two state tables and the cache
# that survives a rebuild.
NEW_TABLES = {
    "global_android_files",
    "global_ios_files",
    "japan_android_packs",
    "japan_android_bundles",
    "japan_ios_packs",
    "japan_ios_bundles",
    "japan_windows_packs",
    "japan_windows_bundles",
    "target_versions",
    "revisions",
    "japan_api_cache",
}

OLD_CATALOG_TABLES = (
    "global_android",
    "global_ios",
    "japan_android",
    "japan_ios",
    "japan_windows",
)
OLD_TABLES = OLD_CATALOG_TABLES + ("versions", "catalog_revision")


def _table_names(db):
    conn = sqlite3.connect(db)
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        conn.close()


def _row_count(db, table_name):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
    finally:
        conn.close()


def _seed_old_schema(db, with_catalog_rows=True):
    """Create the pre-normalization schema with raw SQL.

    A genuinely old database predates the new tables, so it cannot be built
    with `save_game_files`. Like any database an old release left behind, it is
    already in WAL mode — seeding it as rollback-journal (the SQLite default)
    makes concurrent `init_database` calls contend on a shared lock file and
    fail intermittently with "database is locked".
    """
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE versions (
        platform TEXT PRIMARY KEY,
        version TEXT NOT NULL,
        last_check TIMESTAMP NOT NULL,
        last_update TIMESTAMP NOT NULL,
        defer_until TIMESTAMP
    )""")
    for table_name in OLD_CATALOG_TABLES:
        conn.execute(f"""CREATE TABLE {table_name} (
            path TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            hash_type TEXT NOT NULL,
            hash_value TEXT NOT NULL,
            size INTEGER NOT NULL,
            bundle_files TEXT
        )""")
    conn.execute("""CREATE TABLE catalog_revision (
        table_name TEXT PRIMARY KEY,
        hash TEXT NOT NULL,
        changed_at TIMESTAMP NOT NULL
    )""")
    conn.execute("""CREATE TABLE japan_api_cache (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        version TEXT NOT NULL,
        api_url TEXT NOT NULL
    )""")
    conn.execute(
        "INSERT INTO japan_api_cache (id, version, api_url) VALUES (1, ?, ?)",
        ("1.2.3", "https://api.example"),
    )
    if with_catalog_rows:
        for platform in TARGETS:
            conn.execute(
                "INSERT INTO versions "
                "(platform, version, last_check, last_update, defer_until) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    platform,
                    f"version-{platform}",
                    "2024-02-03T04:05:06",
                    "2024-01-02T03:04:05",
                    None,
                ),
            )
            conn.execute(
                f"INSERT INTO {get_table_name(platform)} "
                "(path, url, hash_type, hash_value, size, bundle_files) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (f"{platform}/a.bundle", "https://cdn/a", "md5", platform, 10, None),
            )
            conn.execute(
                "INSERT INTO catalog_revision (table_name, hash, changed_at) "
                "VALUES (?, ?, ?)",
                (get_table_name(platform), "old-hash", "2024-01-02T03:04:05"),
            )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# get_table_name
# ---------------------------------------------------------------------------

class TestGetTableName:
    def test_global_android(self):
        assert get_table_name("global-android") == "global_android"

    def test_japan_android(self):
        assert get_table_name("japan-android") == "japan_android"

    def test_japan_windows(self):
        assert get_table_name("japan-windows") == "japan_windows"

    def test_ios_tables(self):
        assert get_table_name("global-ios") == "global_ios"
        assert get_table_name("japan-ios") == "japan_ios"

    def test_unknown_returns_empty(self):
        assert get_table_name("unknown-platform") == ""


# ---------------------------------------------------------------------------
# init_database
# ---------------------------------------------------------------------------

class TestInitDatabase:
    def test_creates_target_versions_table(self, tmp_path):
        db = tmp_path / "test.db"
        init_database(db)
        assert "target_versions" in _table_names(db)

    def test_creates_new_catalog_tables(self, tmp_path):
        db = tmp_path / "test.db"
        init_database(db)
        assert NEW_TABLES <= _table_names(db)

    def test_does_not_create_old_tables(self, tmp_path):
        db = tmp_path / "test.db"
        init_database(db)
        assert set(OLD_TABLES) & _table_names(db) == set()

    def test_idempotent(self, tmp_path):
        db = tmp_path / "test.db"
        init_database(db)
        init_database(db)


class TestDatabasePragmasAndSchema:
    def test_wal_and_auto_vacuum_persisted(self, tmp_path):
        db = tmp_path / "catalog.db"
        init_database(db)
        conn = sqlite3.connect(db)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 1  # FULL
        conn.close()

    def test_global_path_is_pk_no_autoincrement(self, tmp_path):
        db = tmp_path / "catalog.db"
        init_database(db)
        conn = sqlite3.connect(db)
        cols = {
            c[1]: c
            for c in conn.execute("PRAGMA table_info(global_android_files)").fetchall()
        }
        assert "id" not in cols          # no surrogate id
        assert cols["path"][5] == 1      # path is the primary key
        seq = conn.execute(
            "SELECT name FROM sqlite_master WHERE name='sqlite_sequence'"
        ).fetchall()
        conn.close()
        assert seq == []                 # no AUTOINCREMENT → no sqlite_sequence

    def test_japan_packs_and_bundles_columns(self, tmp_path):
        db = tmp_path / "catalog.db"
        init_database(db)
        conn = sqlite3.connect(db)
        pack_cols = {
            c[1]: c
            for c in conn.execute("PRAGMA table_info(japan_windows_packs)").fetchall()
        }
        bundle_cols = {
            c[1]: c
            for c in conn.execute("PRAGMA table_info(japan_windows_bundles)").fetchall()
        }
        bundle_pk = conn.execute("PRAGMA table_info(japan_windows_bundles)").fetchall()
        conn.close()

        assert pack_cols["id"][5] == 1                  # INTEGER PRIMARY KEY
        assert pack_cols["path"][3] == 1                # UNIQUE
        assert {"path", "url", "hash_type", "hash_value", "size"} <= set(pack_cols)
        assert {"pack_id", "position", "filename", "filename_lc"} == set(bundle_cols)
        assert [row[1] for row in sorted(bundle_pk, key=lambda r: r[5]) if row[5]] == [
            "pack_id",
            "position",
        ]

    def test_each_catalog_table_indexes_lowercase_filename(self, tmp_path):
        db = tmp_path / "catalog.db"
        init_database(db)
        conn = sqlite3.connect(db)
        indexed = {
            (row[0], row[1] or "")
            for row in conn.execute(
                "SELECT tbl_name, sql FROM sqlite_master WHERE type = 'index'"
            )
        }
        conn.close()
        for table_name in (
            "global_android_files",
            "global_ios_files",
            "japan_android_bundles",
            "japan_ios_bundles",
            "japan_windows_bundles",
        ):
            assert any(
                tbl == table_name and "filename_lc" in sql for tbl, sql in indexed
            ), table_name

    def test_ios_tables_have_the_same_schema_as_global(self, tmp_path):
        db = tmp_path / "catalog.db"
        init_database(db)
        conn = sqlite3.connect(db)
        global_schema = conn.execute("PRAGMA table_info(global_android_files)").fetchall()
        global_ios_schema = conn.execute("PRAGMA table_info(global_ios_files)").fetchall()
        japan_schema = conn.execute("PRAGMA table_info(japan_android_packs)").fetchall()
        japan_ios_schema = conn.execute("PRAGMA table_info(japan_ios_packs)").fetchall()
        conn.close()

        assert global_ios_schema == global_schema
        assert japan_ios_schema == japan_schema

        for platform in (Platform.GLOBAL_ANDROID, "global-ios", "japan-ios"):
            table = get_table_name(platform)
            members = ["iOS/a.bundle"] if platform.startswith("japan") else None
            save_game_files(db, table, [
                ("iOS/a.bundle", "https://cdn/a", "md5", "h1", 10, members),
            ])
            assert get_game_files(db, table) == [
                ("iOS/a.bundle", "https://cdn/a", "md5", "h1", 10, members),
            ]

    def test_save_then_read_roundtrip(self, tmp_path):
        db = tmp_path / "catalog.db"
        init_database(db)
        table = get_table_name("global-android")
        save_game_files(db, table, [
            ("Android/a.bundle", "https://cdn/a", "md5", "h1", 10, None),
        ])
        rows = get_game_files(db, table)
        assert rows == [("Android/a.bundle", "https://cdn/a", "md5", "h1", 10, None)]


# ---------------------------------------------------------------------------
# Rebuild from the old schema (spec §4)
# ---------------------------------------------------------------------------

class TestRebuild:
    def test_old_schema_is_dropped_and_japan_api_cache_kept(self, tmp_path):
        db = tmp_path / "legacy.db"
        _seed_old_schema(db)

        init_database(db)

        tables = _table_names(db)
        assert set(OLD_TABLES) & tables == set()
        assert NEW_TABLES <= tables
        for table_name in NEW_TABLES - {"japan_api_cache"}:
            assert _row_count(db, table_name) == 0, table_name

        conn = sqlite3.connect(db)
        api_cache = conn.execute(
            "SELECT id, version, api_url FROM japan_api_cache"
        ).fetchall()
        conn.close()
        assert api_cache == [(1, "1.2.3", "https://api.example")]

        # No stale version row → every target is due for a check...
        for target in TARGETS:
            assert should_check_version(db, target) is True, target
        # ...and no catalog revision survives.
        for target in TARGETS:
            assert get_revision(db, target) is None, target

    def test_old_tables_reappearing_reset_new_tables(self, tmp_path):
        # Simulates rollback to the old version and back: data from before the
        # rollback must not be trusted, because the old version pruned the
        # cache against a catalog the new rows don't describe.
        db = tmp_path / "rolled-back.db"
        init_database(db)
        save_game_files(db, "global_android", [
            ("Android/a.bundle", "https://cdn/a", "md5", "h1", 10, None),
        ])
        save_game_files(db, "japan_windows", [
            ("Pack.zip", "https://jp/Pack.zip", "crc32", "1", 10, ["a.bundle"]),
        ])
        update_version(db, "global-android", "1.0.0")

        conn = sqlite3.connect(db)
        conn.execute("""CREATE TABLE versions (
            platform TEXT PRIMARY KEY,
            version TEXT NOT NULL,
            last_check TIMESTAMP NOT NULL,
            last_update TIMESTAMP NOT NULL,
            defer_until TIMESTAMP
        )""")
        conn.execute(
            "INSERT INTO versions (platform, version, last_check, last_update) "
            "VALUES (?, ?, ?, ?)",
            ("global-android", "0.9.0", "2024-01-01T00:00:00", "2024-01-01T00:00:00"),
        )
        conn.commit()
        conn.close()

        init_database(db)

        tables = _table_names(db)
        assert "versions" not in tables
        assert {"global_android_files", "japan_windows_packs"} <= tables
        assert _row_count(db, "global_android_files") == 0
        assert _row_count(db, "japan_windows_packs") == 0
        assert _row_count(db, "japan_windows_bundles") == 0
        assert _row_count(db, "revisions") == 0
        assert _row_count(db, "target_versions") == 0
        assert should_check_version(db, "global-android") is True
        assert get_revision(db, "global-android") is None

    def test_current_schema_needs_no_write_lock(self, tmp_path):
        db = tmp_path / "catalog.db"
        init_database(db)

        holder = sqlite3.connect(db)
        holder.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            init_database(db)
            elapsed = time.monotonic() - started
        finally:
            holder.rollback()
            holder.close()
        # A write attempt would wait out the 5s busy timeout.
        assert elapsed < 1.0

    def test_concurrent_init_of_old_db(self, tmp_path):
        db = tmp_path / "legacy.db"
        _seed_old_schema(db, with_catalog_rows=False)

        def run():
            init_database(db)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(run) for _ in range(4)]
            for future in futures:
                future.result()  # re-raises any thread exception

        tables = _table_names(db)
        assert set(OLD_TABLES) & tables == set()
        assert NEW_TABLES <= tables

    @pytest.mark.parametrize("missing", ["revisions", "target_versions"])
    def test_missing_state_table_needs_rebuild(self, tmp_path, missing):
        # Spec §4: a database holds every new table, state tables included,
        # or the whole schema is rebuilt.
        db = tmp_path / "catalog.db"
        init_database(db)
        conn = sqlite3.connect(db)
        conn.execute(f"DROP TABLE {missing}")
        conn.commit()
        conn.close()

        init_database(db)

        assert missing in _table_names(db)


# ---------------------------------------------------------------------------
# should_check_version / update_version / get_stored_version
# ---------------------------------------------------------------------------

class TestVersionLogic:
    @pytest.fixture
    def db(self, tmp_path):
        path = tmp_path / "test.db"
        init_database(path)
        return path

    def test_no_record_returns_true(self, db):
        assert should_check_version(db, "global-android") is True

    def test_recent_check_returns_false(self, db):
        update_version(db, "global-android", "1.0.0")
        assert should_check_version(db, "global-android", check_interval=timedelta(hours=4)) is False

    def test_old_check_returns_true(self, db):
        old_time = (datetime.now() - timedelta(hours=5)).isoformat()
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO target_versions (platform, version, last_check, last_update) VALUES (?, ?, ?, ?)",
            ("global-android", "1.0.0", old_time, old_time),
        )
        conn.commit()
        conn.close()
        assert should_check_version(db, "global-android", check_interval=timedelta(hours=4)) is True

    def test_force_returns_true(self, db):
        update_version(db, "global-android", "1.0.0")
        assert should_check_version(db, "global-android", force=True) is True

    def test_update_and_get_stored_version(self, db):
        update_version(db, "global-android", "1.2.3")
        assert get_stored_version(db, "global-android") == "1.2.3"

    def test_get_stored_version_missing_returns_none(self, db):
        assert get_stored_version(db, "global-android") is None

    def test_update_version_overwrites(self, db):
        update_version(db, "global-android", "1.0.0")
        update_version(db, "global-android", "2.0.0", is_new_version=True)
        assert get_stored_version(db, "global-android") == "2.0.0"


# ---------------------------------------------------------------------------
# defer window: set_defer / clear_defer / should_check_version interaction
# ---------------------------------------------------------------------------

def _insert_due_row(db, platform="japan-android"):
    """Insert a version row whose last_check is old enough to be due."""
    old = (datetime.now() - timedelta(hours=5)).isoformat()
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO target_versions (platform, version, last_check, last_update) VALUES (?, ?, ?, ?)",
        (platform, "1.0.0", old, old),
    )
    conn.commit()
    conn.close()


def _read_defer(db, platform="japan-android"):
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT defer_until FROM target_versions WHERE platform = ?", (platform,)).fetchone()
    conn.close()
    return row[0] if row else None


class TestDeferLogic:
    @pytest.fixture
    def db(self, tmp_path):
        path = tmp_path / "test.db"
        init_database(path)
        return path

    def test_active_defer_blocks_otherwise_due_check(self, db):
        _insert_due_row(db)
        # due by interval on its own
        assert should_check_version(db, "japan-android", check_interval=timedelta(hours=4)) is True
        # an active defer window holds the check off
        set_defer(db, "japan-android", datetime.now() + timedelta(minutes=10))
        assert should_check_version(db, "japan-android", check_interval=timedelta(hours=4)) is False

    def test_expired_defer_falls_back_to_interval(self, db):
        _insert_due_row(db)
        set_defer(db, "japan-android", datetime.now() - timedelta(minutes=1))  # already past
        assert should_check_version(db, "japan-android", check_interval=timedelta(hours=4)) is True

    def test_force_overrides_active_defer(self, db):
        update_version(db, "japan-android", "1.0.0")
        set_defer(db, "japan-android", datetime.now() + timedelta(minutes=10))
        assert should_check_version(db, "japan-android", force=True) is True

    def test_successful_update_clears_defer(self, db):
        update_version(db, "japan-android", "1.0.0")
        set_defer(db, "japan-android", datetime.now() + timedelta(minutes=10))
        update_version(db, "japan-android", "1.1.0", is_new_version=True)
        assert _read_defer(db) is None

    def test_clear_defer(self, db):
        update_version(db, "japan-android", "1.0.0")
        set_defer(db, "japan-android", datetime.now() + timedelta(minutes=10))
        clear_defer(db, "japan-android")
        assert _read_defer(db) is None

    def test_set_defer_noop_without_row(self, db):
        # no version row yet -> nothing stale to serve -> defer is a no-op
        set_defer(db, "japan-android", datetime.now() + timedelta(minutes=10))
        assert should_check_version(db, "japan-android") is True


# ---------------------------------------------------------------------------
# save_game_files — row shape
# ---------------------------------------------------------------------------

ROW_A = ("Android/a.bundle", "https://cdn/a", "md5", "AB12", 10, None)
ROW_B = ("Android/b.bundle", "https://cdn/b", "md5", "cd34", 20, None)

PACK_A = ("Pack_A.zip", "https://jp/Pack_A.zip", "crc32", "111", 100,
          ["B/y.bundle", "A/x.bundle"])
PACK_B = ("Pack_B.zip", "https://jp/Pack_B.zip", "crc32", "222", 200,
          ["C/z.bundle"])


class TestSaveGameFiles:
    def test_rows_round_trip_with_order_and_duplicate_members(self, tmp_path):
        db = tmp_path / "save.db"
        init_database(db)
        packs = [
            PACK_A,
            ("Pack_C.zip", "https://jp/Pack_C.zip", "crc32", "333", 300,
             ["z.bundle", "a.bundle", "z.bundle"]),
        ]
        save_game_files(db, "japan_windows", packs)
        assert get_game_files(db, "japan_windows") == packs

    def test_global_members_are_none_and_empty_japan_is_a_list(self, tmp_path):
        db = tmp_path / "save.db"
        init_database(db)
        save_game_files(db, "global_ios", [ROW_A])
        save_game_files(db, "japan_ios", [
            ("Empty.zip", "https://jp/Empty.zip", "crc32", "1", 10, []),
        ])
        assert get_game_files(db, "global_ios")[0][5] is None
        assert get_game_files(db, "japan_ios")[0][5] == []

    def test_unknown_table_raises(self, tmp_path):
        db = tmp_path / "save.db"
        init_database(db)
        with pytest.raises(ValueError):
            save_game_files(db, "nope", [ROW_A])


# ---------------------------------------------------------------------------
# stored order (spec §6: Global by rowid, Japan by packs.id + position)
# ---------------------------------------------------------------------------

# Deliberately not in path order (p06 sorts between p03 and p09).
GLOBAL_UNSORTED = [
    ("Android/p09.bundle", "https://cdn/p09", "md5", "h09", 9, None),
    ("Android/p03.bundle", "https://cdn/p03", "md5", "h03", 3, None),
    ("Android/p06.bundle", "https://cdn/p06", "md5", "h06", 6, None),
]

JAPAN_UNSORTED = [
    ("Pack_M.zip", "https://jp/Pack_M.zip", "crc32", "1", 10, ["m.bundle"]),
    ("Pack_A.zip", "https://jp/Pack_A.zip", "crc32", "2", 20, ["a.bundle"]),
    ("Pack_Z.zip", "https://jp/Pack_Z.zip", "crc32", "3", 30, ["z.bundle"]),
]


class TestStoredOrder:
    def test_global_returns_rows_in_saved_order(self, tmp_path):
        db = tmp_path / "order.db"
        init_database(db)
        save_game_files(db, "global_android", GLOBAL_UNSORTED)
        assert get_game_files(db, "global_android") == GLOBAL_UNSORTED

    def test_japan_returns_packs_in_saved_order(self, tmp_path):
        db = tmp_path / "order.db"
        init_database(db)
        save_game_files(db, "japan_windows", JAPAN_UNSORTED)
        assert get_game_files(db, "japan_windows") == JAPAN_UNSORTED

    def test_global_revision_hash_still_uses_path_order(self, tmp_path):
        db = tmp_path / "order.db"
        init_database(db)
        save_game_files(db, "global_android", GLOBAL_UNSORTED)
        expected = bagfd_database._catalog_hash(
            sorted(GLOBAL_UNSORTED, key=lambda row: row[0])
        )
        assert get_revision(db, "global-android")[0] == expected
        assert stored_catalog_hash(db, "global_android") == expected

    def test_japan_revision_hash_still_uses_path_order(self, tmp_path):
        db = tmp_path / "order.db"
        init_database(db)
        save_game_files(db, "japan_windows", JAPAN_UNSORTED)
        expected = bagfd_database._catalog_hash(
            sorted(JAPAN_UNSORTED, key=lambda row: row[0])
        )
        assert get_revision(db, "japan-windows")[0] == expected
        assert stored_catalog_hash(db, "japan_windows") == expected

    def test_resaved_catalog_takes_a_fresh_stored_order(self, tmp_path):
        db = tmp_path / "order.db"
        init_database(db)
        save_game_files(db, "global_android", GLOBAL_UNSORTED)
        # Changed content (new hash_value), reversed: a rewrite, so the new
        # stored order applies. An unchanged catalog is not written at all
        # (spec §5), so it would keep the old rowids.
        reordered = [
            (path, url, hash_type, "new", size, members)
            for path, url, hash_type, _old, size, members in reversed(GLOBAL_UNSORTED)
        ]
        save_game_files(db, "global_android", reordered)
        assert get_game_files(db, "global_android") == reordered


class TestStoredCatalogSnapshot:
    """Readers must see one committed catalog version (spec §6)."""

    OLD_PACKS = [
        ("Pack_1.zip", "https://jp/1.zip", "crc32", "1", 10, ["one.bundle"]),
        ("Pack_2.zip", "https://jp/2.zip", "crc32", "2", 20, ["two.bundle"]),
    ]
    NEW_PACKS = [
        ("Pack_1.zip", "https://jp/1.zip", "crc32", "9", 10, ["nine.bundle"]),
        ("Pack_2.zip", "https://jp/2.zip", "crc32", "8", 20, ["eight.bundle"]),
    ]

    @staticmethod
    def _commit_before_last_pack_bundles(db, monkeypatch):
        """Commit a new catalog from another connection mid-read.

        Fires just before the second distinct pack's bundle query, so a reader
        without a snapshot mixes the old pack list with the new names.
        """
        real_connect = bagfd_database._connect
        state = {"packs": set()}

        def save():
            # Through a fresh connection, as another process would.
            monkeypatch.setattr(bagfd_database, "_connect", real_connect)
            try:
                save_game_files(
                    db, "japan_windows", TestStoredCatalogSnapshot.NEW_PACKS,
                )
            finally:
                monkeypatch.setattr(
                    bagfd_database, "_connect", wrapper_connect,
                )
            state["saved"] = True

        class Cursor:
            def __init__(self, cursor, connection):
                self.cursor = cursor
                self.connection = connection

            def execute(self, sql, params=()):
                if "_bundles" in sql and params:
                    state["packs"].add(params[0])
                    if len(state["packs"]) == 2 and not state.get("saved"):
                        save()
                self.cursor.execute(sql, params)
                return self

            def __iter__(self):
                return iter(self.cursor)

            def __getattr__(self, name):
                return getattr(self.cursor, name)

        class Connection:
            def __init__(self, conn):
                self.conn = conn

            def cursor(self):
                return Cursor(self.conn.cursor(), self)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        def wrapper_connect(path):
            return Connection(real_connect(path))

        monkeypatch.setattr(bagfd_database, "_connect", wrapper_connect)
        return state

    def test_get_game_files_japan_reads_one_catalog_version(self, tmp_path, monkeypatch):
        db = tmp_path / "snap.db"
        init_database(db)
        save_game_files(db, "japan_windows", self.OLD_PACKS)
        state = self._commit_before_last_pack_bundles(db, monkeypatch)

        assert get_game_files(db, "japan_windows") == self.OLD_PACKS
        assert state.get("saved") is True

        monkeypatch.undo()
        assert get_game_files(db, "japan_windows") == self.NEW_PACKS

    def test_stored_catalog_hash_reads_one_catalog_version(self, tmp_path, monkeypatch):
        db = tmp_path / "snap.db"
        init_database(db)
        save_game_files(db, "japan_windows", self.OLD_PACKS)
        expected = stored_catalog_hash(db, "japan_windows")
        state = self._commit_before_last_pack_bundles(db, monkeypatch)

        assert stored_catalog_hash(db, "japan_windows") == expected
        assert state.get("saved") is True


# ---------------------------------------------------------------------------
# get_game_files_by_path is Global-only
# ---------------------------------------------------------------------------

class TestGetGameFilesByPath:
    def test_global_returns_selected_rows(self, tmp_path):
        db = tmp_path / "bypath.db"
        init_database(db)
        save_game_files(db, "global_android", GLOBAL_UNSORTED)
        rows = get_game_files_by_path(
            db, "global_android", {"Android/p09.bundle", "Android/p03.bundle"},
        )
        assert sorted(rows) == sorted(GLOBAL_UNSORTED[:2])

    @pytest.mark.parametrize("table_name", sorted(bagfd_database.JAPAN_TABLE_NAMES))
    def test_japan_table_raises(self, tmp_path, table_name):
        db = tmp_path / "bypath.db"
        init_database(db)
        with pytest.raises(ValueError, match="Global"):
            get_game_files_by_path(db, table_name, {"Pack_A.zip"})


# ---------------------------------------------------------------------------
# catalog revision (spec §5)
# ---------------------------------------------------------------------------

# The expected revisions are written here by hand as the literal payload of
# spec §5 — rows ordered by path, one JSON array line per row, then one JSON
# string line per bundle name in stored order. `ensure_ascii` default applies.
GLOBAL_PAYLOAD = (
    '["Android/a.bundle","https://cdn/a","md5","ab12",10]\n'
    '["Android/b.bundle","https://cdn/b","md5","cd34",20]\n'
)
GLOBAL_REVISION = "cf94c8d0e575c90f4536b53a9836df01ff13b4963a6d9f3dd36486fbf1f9095f"

JAPAN_PAYLOAD = (
    '["Pack_A.zip","https://jp/Pack_A.zip","crc32","111",100]\n'
    '"B/y.bundle"\n'
    '"A/x.bundle"\n'
    '["Pack_B.zip","https://jp/Pack_B.zip","crc32","222",200]\n'
    '"C/z.bundle"\n'
)
JAPAN_REVISION = "36d69380b997f599ba536a514bbb3ec361a346adb778ae1d3c10010769aa3a48"


class TestCatalogRevision:
    def test_none_before_any_catalog(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        assert get_revision(db, "global-android") is None

    def test_unknown_platform_raises(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        with pytest.raises(ValueError):
            get_revision(db, "nope")

    def test_revision_hash_format(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        # Pin the literals so a spec drift fails here, not only downstream.
        assert hashlib.sha256(GLOBAL_PAYLOAD.encode()).hexdigest() == GLOBAL_REVISION
        assert hashlib.sha256(JAPAN_PAYLOAD.encode()).hexdigest() == JAPAN_REVISION

        save_game_files(db, "global_android", [ROW_B, ROW_A])  # unsorted input
        assert get_revision(db, "global-android")[0] == GLOBAL_REVISION
        save_game_files(db, "japan_windows", [PACK_A, PACK_B])
        assert get_revision(db, "japan-windows")[0] == JAPAN_REVISION

    def test_save_returns_hex_hash_and_timestamp(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        save_game_files(db, "global_android", [ROW_A])
        revision_hash, changed_at = get_revision(db, "global-android")
        assert isinstance(revision_hash, str)
        assert len(revision_hash) == 64
        assert all(c in "0123456789abcdef" for c in revision_hash)
        assert isinstance(changed_at, datetime)

    def test_revision_sensitivity(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)

        def revision(files):
            save_game_files(db, "japan_windows", files)
            return get_revision(db, "japan-windows")[0]

        base = revision([PACK_A, PACK_B])

        # Row order and hash_value casing are not changes.
        assert revision([
            PACK_B[:3] + (PACK_B[3].upper(),) + PACK_B[4:],
            PACK_A[:3] + (PACK_A[3].lower(),) + PACK_A[4:],
        ]) == base

        # Bundle order inside a pack is part of the catalog.
        assert revision([
            PACK_A[:5] + (["A/x.bundle", "B/y.bundle"],),
            PACK_B,
        ]) != base

        # Moving a name to another pack is a change.
        assert revision([
            PACK_A[:5] + (["B/y.bundle"],),
            PACK_B[:5] + (["A/x.bundle", "C/z.bundle"],),
        ]) != base

        # A duplicate name is a change.
        assert revision([
            PACK_A[:5] + (PACK_A[5] + ["B/y.bundle"],),
            PACK_B,
        ]) != base

    def test_content_change_changes_hash(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        save_game_files(db, "global_android", [ROW_A])
        first = get_revision(db, "global-android")[0]
        save_game_files(db, "global_android", [ROW_A, ROW_B])
        assert get_revision(db, "global-android")[0] != first

    def test_same_content_keeps_hash_and_changed_at(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        save_game_files(db, "global_android", [ROW_A, ROW_B])
        first = get_revision(db, "global-android")
        time.sleep(0.01)
        # different order + hash casing only: not a change
        save_game_files(db, "global_android", [
            ROW_B[:3] + (ROW_B[3].upper(),) + ROW_B[4:],
            ROW_A[:3] + (ROW_A[3].lower(),) + ROW_A[4:],
        ])
        assert get_revision(db, "global-android") == first

    def test_platforms_are_independent(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        save_game_files(db, "global_android", [ROW_A])
        assert get_revision(db, "global-ios") is None

    def test_clear_platform_db_removes_rows_and_revision(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        save_game_files(db, "japan_windows", [PACK_A])
        clear_platform_db(db, "japan-windows")
        assert get_game_files(db, "japan_windows") == []
        assert get_revision(db, "japan-windows") is None
        assert _row_count(db, "japan_windows_packs") == 0
        assert _row_count(db, "japan_windows_bundles") == 0

    def test_refetch_same_content_after_clear_gives_same_hash(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        save_game_files(db, "global_android", [ROW_A])
        first = get_revision(db, "global-android")[0]
        clear_platform_db(db, "global-android")
        save_game_files(db, "global_android", [ROW_A])
        assert get_revision(db, "global-android")[0] == first

    def test_revision_matches_stored_rows_after_save_and_clear(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        # Paths whose code-point order differs from case-folded order, plus
        # non-ASCII bundle names.
        global_rows = [
            ("a/y.bundle", "https://cdn/y", "md5", "EF56", 30, None),
            ("B/x.bundle", "https://cdn/x", "md5", "CD34", 20, None),
        ]
        japan_rows = [
            ("Pack_Z.zip", "https://jp/Z.zip", "crc32", "999", 10,
             ["İx", "ΑΣΑ"]),
        ]
        for platform, rows in (
            ("global-android", global_rows),
            ("japan-windows", japan_rows),
        ):
            table_name = get_table_name(platform)
            save_game_files(db, table_name, rows)
            sorted_rows = sorted(rows, key=lambda row: row[0])
            input_hash = bagfd_database._catalog_hash(sorted_rows)
            assert stored_catalog_hash(db, table_name) == input_hash
            assert get_revision(db, platform)[0] == input_hash

        clear_platform_db(db, "global-android")
        assert get_game_files(db, "global_android") == []
        assert get_revision(db, "global-android") is None
        assert _row_count(db, "revisions") == 1  # japan_windows still there


class TestCatalogMatchesRevision:
    def test_true_for_reordered_rows_and_hash_case(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        save_game_files(db, "global_android", [ROW_A, ROW_B])
        assert catalog_matches_revision(db, "global_android", [ROW_B, ROW_A])
        assert catalog_matches_revision(db, "global_android", [
            ROW_A[:3] + ("ab12",) + ROW_A[4:],
            ROW_B,
        ])

    def test_false_for_changed_content(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        save_game_files(db, "japan_windows", [PACK_A])
        assert not catalog_matches_revision(db, "japan_windows", [PACK_B])

    def test_false_when_never_saved(self, tmp_path):
        db = tmp_path / "r.db"
        init_database(db)
        assert not catalog_matches_revision(db, "global_android", [ROW_A])


# ---------------------------------------------------------------------------
# get_file_hashes — prune input
# ---------------------------------------------------------------------------

class TestGetFileHashes:
    def test_global_paths(self, tmp_path):
        db = tmp_path / "h.db"
        init_database(db)
        save_game_files(db, "global_android", [ROW_A, ROW_B])
        assert get_file_hashes(db, "global_android") == {
            "Android/a.bundle": ("md5", "AB12"),
            "Android/b.bundle": ("md5", "cd34"),
        }

    def test_japan_comes_from_packs(self, tmp_path):
        db = tmp_path / "h.db"
        init_database(db)
        save_game_files(db, "japan_windows", [PACK_A, PACK_B])
        assert get_file_hashes(db, "japan_windows") == {
            "Pack_A.zip": ("crc32", "111"),
            "Pack_B.zip": ("crc32", "222"),
        }

    def test_unknown_table_raises(self, tmp_path):
        db = tmp_path / "h.db"
        init_database(db)
        with pytest.raises(ValueError):
            get_file_hashes(db, "nope")
