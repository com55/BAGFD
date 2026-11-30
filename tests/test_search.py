"""
Tests for bagfd.search — SQL narrows candidates, FileFilter decides. No network.

The oracle everywhere is the plain thing the engine replaces: apply
`FileFilter.matches` to every stored row, in stored order.
"""
import re
import sqlite3

import pytest

import bagfd.search
from bagfd.database import get_game_files, init_database, save_game_files
from bagfd.enums import FilterMethod as M
from bagfd.filter import FileFilter
from bagfd.search import prefilter, search_catalog

NAMES = [
    "assets-ch0230-textures_all_1.bundle",
    "assets-CH0230-meshes_all_2.bundle",
    "ch0230_a.bundle",
    "xx-ch0230-prolog.bundle",
    "ch0999.bundle",
    "x[1].bundle",
    "x1.bundle",
    "a%b_c'd\"e.bundle",
    "back\\slash.bundle",
    "with space.bundle",
    "ΑΣΑ.bundle",
    "İx.bundle",
    "ix.bundle",
    "multi\nline.bundle",
    "zz.txt",
    "Same.bundle",
    "same.bundle",
]
GLOBAL = "global-android"
JAPAN = "japan-android"


def _global_rows(names, tag="old"):
    # Directory order is deliberately unrelated to name order.
    return [
        (f"D{(len(names) - i) % 7}/{i}/{name}", f"u/{tag}/{i}", "md5", tag, i, None)
        for i, name in enumerate(names)
    ]


def _japan_rows(names, tag="old"):
    # Pack names are deliberately not in saved order; names repeat across packs.
    third = len(names) // 3
    packs = [
        ("Pack_C.zip", names[:third] + ["ch0230_a.bundle"]),
        ("Pack_A.zip", names[third:2 * third]),
        ("Pack_B.zip", names[2 * third:] + ["ch0230_a.bundle", "ch0230_a.bundle"]),
        ("Pack_Empty.zip", []),
    ]
    return [
        (pack, f"u/{tag}/{pack}", "crc32", tag, 10 + i, members)
        for i, (pack, members) in enumerate(packs)
    ]


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = tmp_path_factory.mktemp("search") / "catalog.db"
    init_database(path)
    save_game_files(path, "global_android", _global_rows(NAMES))
    save_game_files(path, "japan_android", _japan_rows(NAMES))
    return path


def _oracle(db_path, target, filters):
    """(name, path-or-pack) of every stored row any filter accepts, in order."""
    rows = get_game_files(db_path, target.replace("-", "_"))
    found = []
    for path, _url, _ht, _hv, _size, members in rows:
        names = members if target == JAPAN else [path.split("/")[-1]]
        found += [
            (name, path) for name in names if any(f.matches(name) for f in filters)
        ]
    return found


def _keys(records, target):
    return [
        (r.name, r.pack.name if target == JAPAN else r.path) for r in records
    ]


CASES = [
    (M.AUTO, p) for p in [
        "*ch0230*", "ch0230_a.bundle", "assets-*", "assets-ch0230*", "*.bundle",
        "*ch0230*meshes*", "x?.bundle", "x[1].bundle", "x[[]1].bundle", "*[!0-9].txt",
        "*", "?", "*?*", "ch0230", "^ch0", "bundle$", "a|zz", "a%b_c'*", "*%b*",
        "*\"e*", "*\\*", "with space*", "ΑΣ*", "*Σ*", "*x.bundle", "?x.bundle",
        "multi*", "Same.bundle", "same*", "no-such*", "*\x00*", "ch\x000",
        "a\ud800", "*\ud800*",
    ]
] + [
    (method, p)
    for method in (M.CONTAINS, M.STARTS_WITH, M.ENDS_WITH)
    for p in ["", "ch0230", "CH0230", "ΑΣ", "Α", ".bundle", "İ", "i", "a%b_c'", "\x00", "\ud800"]
] + [
    (M.GLOB, ""), (M.GLOB, "x1.bundle"), (M.GLOB, "a|zz*"),
    (M.REGEX, r"ch0230.*\.bundle"), (M.REGEX, "^x[0-9]"),
]


@pytest.mark.parametrize("match_case", [False, True])
@pytest.mark.parametrize("method,pattern", CASES)
@pytest.mark.parametrize("target", [GLOBAL, JAPAN])
def test_search_equals_filtering_every_row(db, target, method, pattern, match_case):
    f = FileFilter(pattern, method, match_case)

    assert _keys(search_catalog(db, target, [f]), target) == _oracle(db, target, [f])


@pytest.mark.parametrize("target", [GLOBAL, JAPAN])
@pytest.mark.parametrize("filters", [
    [("ch0999*", M.AUTO, False), ("*x?.bundle", M.AUTO, False)],
    [("zz", M.STARTS_WITH, True), ("meshes", M.CONTAINS, False), ("ch0230*", M.AUTO, False)],
    # One regex means no SQL narrowing at all; results must still be the union.
    [("same*", M.AUTO, False), ("^ch0", M.REGEX, False)],
    [("*ch0230*", M.AUTO, False), ("ch0230_a.bundle", M.AUTO, False), ("*", M.AUTO, False)],
])
def test_several_filters_give_the_union_once_in_catalog_order(db, target, filters):
    built = [FileFilter(p, m, c) for p, m, c in filters]

    assert _keys(search_catalog(db, target, built), target) == _oracle(db, target, built)


def test_no_filters_finds_nothing(db):
    assert search_catalog(db, GLOBAL, []) == []


@pytest.mark.parametrize("target", [GLOBAL, JAPAN])
def test_invalid_regex_raises_re_error(db, target):
    with pytest.raises(re.error):
        search_catalog(db, target, [FileFilter("(", M.REGEX)])


def test_records_carry_every_catalog_field(db):
    [record] = search_catalog(db, GLOBAL, [FileFilter("ch0999.bundle")])
    row = next(r for r in get_game_files(db, "global_android") if r[0].endswith("/ch0999.bundle"))
    assert (record.name, record.platform, record.path, record.url) == (
        "ch0999.bundle", GLOBAL, row[0], row[1])
    assert (record.hash_type, record.hash_value, record.size, record.pack) == (
        row[2], row[3], row[4], None)

    first = search_catalog(db, JAPAN, [FileFilter("ch0230_a.bundle")])[0]
    assert (first.name, first.platform, first.path, first.url, first.size) == (
        "ch0230_a.bundle", JAPAN, None, None, None)
    pack = get_game_files(db, "japan_android")
    expected = next(r for r in pack if r[0] == first.pack.name)
    assert (first.pack.name, first.pack.url, first.pack.hash_type,
            first.pack.hash_value, first.pack.size, first.pack.files) == expected


def test_results_from_one_pack_share_its_packinfo(db):
    records = search_catalog(db, JAPAN, [FileFilter("*")])
    by_pack = {}
    for record in records:
        by_pack.setdefault(record.pack.name, set()).add(id(record.pack))
    assert by_pack and all(len(ids) == 1 for ids in by_pack.values())


# ---------------------------------------------------------------------------
# prefilter
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pattern,method", [
    ("abc", M.REGEX), ("x[1]*", M.GLOB), ("*", M.GLOB), ("?*?", M.GLOB), ("", M.GLOB),
    ("", M.CONTAINS), ("", M.STARTS_WITH), ("", M.ENDS_WITH),
    ("a\x00b", M.CONTAINS), ("*a\x00*", M.GLOB), ("a\ud800", M.CONTAINS),
    ("a\ud800*", M.GLOB),
])
def test_prefilter_declines_when_sql_cannot_narrow_safely(pattern, method):
    assert prefilter(FileFilter(pattern, method)) is None


@pytest.mark.parametrize("pattern,method", [
    ("*CH0230*", M.GLOB), ("CH0230.bundle", M.GLOB), ("CH0230*", M.GLOB),
    ("CH0230", M.CONTAINS), ("CH0230", M.STARTS_WITH), ("CH0230", M.ENDS_WITH),
])
def test_prefilter_column_follows_the_case_rule(pattern, method):
    sql, params = prefilter(FileFilter(pattern, method))
    assert "filename_lc" in sql
    assert params and all(value == value.lower() for value in params)

    sql, params = prefilter(FileFilter(pattern, method, match_case=True))
    assert "filename_lc" not in sql and "filename" in sql
    assert any("CH0230" in value for value in params)


@pytest.mark.parametrize("table", ["global_android_files", "japan_android_bundles"])
@pytest.mark.parametrize("pattern,method", [
    ("ch0230_a.bundle", M.GLOB), ("ch0230*", M.GLOB), ("ch0230", M.STARTS_WITH),
])
def test_exact_and_prefix_searches_use_the_index(db, table, pattern, method):
    sql, params = prefilter(FileFilter(pattern, method))
    conn = sqlite3.connect(db)
    plan = " ".join(row[-1] for row in conn.execute(
        f"EXPLAIN QUERY PLAN SELECT rowid, filename FROM {table} WHERE {sql}", params))
    conn.close()

    assert "USING INDEX" in plan or "USING COVERING INDEX" in plan, plan


@pytest.mark.parametrize("pattern", ["a\U0010ffff", "a퟿"])
def test_prefix_without_a_safe_upper_bound_still_matches(tmp_path, pattern):
    db_path = tmp_path / "c.db"
    init_database(db_path)
    save_game_files(db_path, "global_android", _global_rows([pattern + "z", "a", "b"]))
    f = FileFilter(pattern, M.STARTS_WITH)

    assert [r.name for r in search_catalog(db_path, GLOBAL, [f])] == [pattern + "z"]


# ---------------------------------------------------------------------------
# SQLite limits and one snapshot per call
# ---------------------------------------------------------------------------

def _many_filters():
    """1100 filters whose matches overlap across statement chunks."""
    filters = []
    for i in range(1100):
        if i % 3 == 0:
            filters.append(FileFilter(f"f{i % 40:02d}", M.STARTS_WITH))  # 2 params
        elif i % 3 == 1:
            filters.append(FileFilter(f"*{i % 40:02d}.bundle"))
        else:
            filters.append(FileFilter(f"f{i % 40:02d}.bundle"))
    return filters


@pytest.mark.parametrize("target", [GLOBAL, JAPAN])
def test_many_filters_fit_old_sqlite_limits(tmp_path, monkeypatch, target):
    db_path = tmp_path / "c.db"
    init_database(db_path)
    names = [f"f{i:02d}.bundle" for i in range(60)]
    rows = _global_rows(names) if target == GLOBAL else _japan_rows(names)
    save_game_files(db_path, target.replace("-", "_"), rows)
    real = bagfd.search._connect

    def limited(path):
        conn = real(path)
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        return conn

    monkeypatch.setattr("bagfd.search._connect", limited)
    filters = _many_filters()

    found = _keys(search_catalog(db_path, target, filters), target)

    assert found == _oracle(db_path, target, filters)
    assert len(found) == len(set(found)) or target == JAPAN


def test_more_matches_than_the_parameter_limit(tmp_path, monkeypatch):
    db_path = tmp_path / "c.db"
    init_database(db_path)
    save_game_files(db_path, "global_android",
                    _global_rows([f"f{i:04d}.bundle" for i in range(1500)]))
    real = bagfd.search._connect

    def limited(path):
        conn = real(path)
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        return conn

    monkeypatch.setattr("bagfd.search._connect", limited)

    assert len(search_catalog(db_path, GLOBAL, [FileFilter("*")])) == 1500


@pytest.mark.parametrize("filter_count", [1, 300])  # 300 -> several candidate statements
@pytest.mark.parametrize("target", [GLOBAL, JAPAN])
def test_a_refresh_during_a_search_is_not_seen(tmp_path, monkeypatch, target, filter_count):
    db_path = tmp_path / "c.db"
    init_database(db_path)
    names = [f"f{i:03d}.bundle" for i in range(300)]
    build = _global_rows if target == GLOBAL else _japan_rows
    table = target.replace("-", "_")
    save_game_files(db_path, table, build(names, "old"))
    real = bagfd.search._connect
    selects = []

    class Connection:
        """Commits another catalog just before the search's second SELECT."""

        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if sql.lstrip().upper().startswith("SELECT"):
                selects.append(sql)
                if len(selects) == 2:
                    save_game_files(db_path, table, build(
                        [f"f{i:03d}.bundle" for i in range(299, -1, -1)], "new"))
            return self.conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    monkeypatch.setattr("bagfd.search._connect", lambda path: Connection(real(path)))
    filters = (
        [FileFilter("*.bundle")] if filter_count == 1
        else [FileFilter(f"f{i:03d}.bundle") for i in range(filter_count)]
    )

    records = search_catalog(db_path, target, filters)

    assert len(selects) >= 2
    if target == GLOBAL:
        assert {r.hash_value for r in records} == {"old"}
        assert [r.name for r in records] == names
    else:
        assert {r.pack.hash_value for r in records} == {"old"}
        old = {row[0]: row[5] for row in _japan_rows(names, "old")}
        assert all(r.pack.files == old[r.pack.name] for r in records)
    assert {row[3] for row in get_game_files(db_path, table)} == {"new"}
