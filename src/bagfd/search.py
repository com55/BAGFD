"""Catalog search: SQLite narrows the candidates, `FileFilter` decides.

The SQL condition built for a filter only has to keep every name the filter
could accept; it may keep more. Whether a name matches is always answered by
`FileFilter`, so matching behaves the same however the candidates were found.
A search reads inside one read transaction and builds records only for hits.
A `FileLimit` is counted while candidates are scanned and enforced before any
record is built.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .database import JAPAN_TABLE_NAMES, _connect, get_table_name
from .enums import FilterMethod
from .filter import AnyFilter, FileFilter
from .models import FileInfo, PackInfo, TooManyFilesError

# Conditions per statement. An OR chain of about 1000 terms exceeds SQLite's
# expression depth limit. A condition binds at most two parameters, so this also
# stays well under the 999 that older SQLite builds allow.
_MAX_TERMS = 200
_KEY_CHUNK = 400  # two parameters per Japan bundle key


def _next_prefix(prefix: str) -> str | None:
    """The smallest string above every string starting with ``prefix``.

    None when bumping the last character leaves the valid code points.
    """
    bumped = ord(prefix[-1]) + 1
    if bumped > 0x10FFFF or 0xD800 <= bumped <= 0xDFFF:
        return None
    return prefix[:-1] + chr(bumped)


def _starts_with(column: str, prefix: str) -> tuple[str, list[str]]:
    upper = _next_prefix(prefix)
    if upper is None:
        return f"instr({column}, ?) > 0", [prefix]
    # SQLite compares text by UTF-8 bytes, which is code-point order.
    return f"({column} >= ? AND {column} < ?)", [prefix, upper]


def prefilter(f: FileFilter) -> tuple[str, list[str]] | None:
    """SQL condition keeping every name ``f`` could match.

    The condition refers to ``filename_lc`` (case ignored) or ``filename``
    (``match_case``). Case-sensitive filters must not narrow on the lowercased
    column: `str.lower` preserves neither prefixes nor length.

    Returns:
        ``(condition, parameters)``, or None when SQL can't narrow safely and
        every row has to be checked.
    """
    method = f.filter_method
    if method == FilterMethod.REGEX:
        return None
    column, text = "filename", f.pattern
    if not f.match_case:
        column, text = "filename_lc", text.lower()
    # SQLite text functions stop at NUL, and a lone surrogate can't be bound.
    if "\x00" in text or any("\ud800" <= char <= "\udfff" for char in text):
        return None

    if method == FilterMethod.GLOB:
        if "[" in text or not text:
            return None
        if "*" not in text and "?" not in text:
            return f"{column} = ?", [text]
        stem = text[:-1]
        if text.endswith("*") and stem and "*" not in stem and "?" not in stem:
            return _starts_with(column, stem)
        text = max(re.split(r"[*?]", text), key=len)
    if not text:
        return None
    if method == FilterMethod.STARTS_WITH:
        return _starts_with(column, text)
    return f"instr({column}, ?) > 0", [text]


def _conditions(filters: list[FileFilter]) -> Iterator[tuple[str, list[str]]]:
    """Yield ``(WHERE clause, parameters)`` per candidate statement.

    If any filter can't be narrowed the whole table has to be read anyway, so
    a single unfiltered statement is used.
    """
    narrowed = [prefilter(f) for f in filters]
    if any(condition is None for condition in narrowed):
        yield "", []
        return
    terms: list[str] = []
    params: list[str] = []
    for term, values in narrowed:
        if len(terms) == _MAX_TERMS:
            yield " WHERE " + " OR ".join(terms), params
            terms, params = [], []
        terms.append(term)
        params.extend(values)
    if terms:
        yield " WHERE " + " OR ".join(terms), params


@dataclass(frozen=True)
class FileLimit:
    """How many files a search may find before it raises `TooManyFilesError`.

    Attributes:
        max_files: The most allowed.
        scope: What is counted. ``"rows"``: every matching catalog row.
            ``"total"``: the combined result; for Japan, unique names.
            ``"per_pattern"``: each filter on its own, counted like ``"total"``.
    """

    max_files: int
    scope: Literal["rows", "total", "per_pattern"]


def _matching_rows(conn: sqlite3.Connection, source: str, key_columns: str,
                   filters: list[FileFilter]) -> Iterator[tuple[tuple, str]]:
    """Yield ``(row key, filename)`` for rows in ``source`` any filter accepts.

    The cursor is iterated, never collected. A row can be yielded once per
    candidate statement that selects it.
    """
    judge = AnyFilter(filters)
    width = len(key_columns.split(","))
    for where, params in _conditions(filters):
        for row in conn.execute(f"SELECT {key_columns}, filename FROM {source}{where}", params):
            if judge.matches(row[width]):
                yield row[:width], row[width]


def _exact_count(conn: sqlite3.Connection, source: str, key_columns: str,
                 filters: list[FileFilter], by_name: bool) -> int:
    """Count every match; only used to report a limit that was exceeded."""
    if len(filters) > _MAX_TERMS:
        # Several statements could return a row twice; one full scan can't.
        judge = AnyFilter(filters)
        rows = (
            name for (name,) in conn.execute(f"SELECT filename FROM {source}")
            if judge.matches(name)
        )
    else:
        rows = (name for _key, name in _matching_rows(conn, source, key_columns, filters))
    if by_name:
        return len(set(rows))
    return sum(1 for _ in rows)


def _find_keys(conn: sqlite3.Connection, source: str, key_columns: str,
               filters: list[FileFilter], limit: FileLimit | None,
               japan: bool) -> dict[tuple, str]:
    """``{row key: filename}`` of every row any filter accepts.

    Raises:
        TooManyFilesError: If the matches exceed ``limit``.
    """
    hits: dict[tuple, str] = {}
    if limit is None:
        for key, name in _matching_rows(conn, source, key_columns, filters):
            hits[key] = name
        return hits

    per_pattern = limit.scope == "per_pattern"
    # Japan counts unique names, except for a single pattern counted by rows.
    by_name = japan and limit.scope != "rows"
    cap = max(limit.max_files + 1, 0)
    # One set of counted units per limit being enforced. A set stops growing
    # just past the limit, and a repeated row doesn't change it.
    counted: list[set] = [set() for _ in (filters if per_pattern else [None])]
    exceeded = False
    for key, name in _matching_rows(conn, source, key_columns, filters):
        if key in hits:
            continue
        unit = name if by_name else key
        for index, units in enumerate(counted):
            if len(units) < cap and (not per_pattern or filters[index].matches(name)):
                units.add(unit)
                if len(units) > limit.max_files:
                    exceeded = True
        if exceeded:
            hits.clear()  # The search will raise; don't keep collecting.
        else:
            hits[key] = name

    for index, units in enumerate(counted):
        if len(units) > limit.max_files:
            wanted = [filters[index]] if per_pattern else filters
            raise TooManyFilesError(
                _exact_count(conn, source, key_columns, wanted, by_name),
                limit.max_files,
            )
    return hits


def _chunks(items: list, size: int) -> Iterator[list]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _global_records(conn: sqlite3.Connection, target: str, table: str,
                    keys: list[tuple]) -> list[FileInfo]:
    records = []
    for chunk in _chunks([key[0] for key in keys], _KEY_CHUNK):
        for path, url, hash_type, hash_value, size, filename in conn.execute(
            f"SELECT path, url, hash_type, hash_value, size, filename FROM {table}_files "
            f"WHERE rowid IN ({','.join('?' * len(chunk))}) ORDER BY rowid",
            chunk,
        ):
            records.append(FileInfo(
                name=filename, platform=target, path=path, url=url,
                hash_type=hash_type, hash_value=hash_value, size=size, pack=None,
            ))
    return records


def _japan_records(conn: sqlite3.Connection, target: str, table: str,
                   keys: list[tuple], names: dict[tuple, str]) -> list[FileInfo]:
    """Records for sorted ``(pack_id, position)`` keys, one `PackInfo` per pack."""
    packs: dict[int, PackInfo] = {}
    for chunk in _chunks(sorted({key[0] for key in keys}), _KEY_CHUNK):
        rows = conn.execute(
            f"SELECT id, path, url, hash_type, hash_value, size FROM {table}_packs "
            f"WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        ).fetchall()
        for pack_id, path, url, hash_type, hash_value, size in rows:
            files = [row[0] for row in conn.execute(
                f"SELECT filename FROM {table}_bundles WHERE pack_id = ? ORDER BY position",
                (pack_id,),
            )]
            packs[pack_id] = PackInfo(
                name=path, url=url, hash_type=hash_type,
                hash_value=hash_value, size=size, files=files,
            )
    return [
        FileInfo(
            name=names[key], platform=target, path=None, url=None,
            hash_type=None, hash_value=None, size=None, pack=packs[key[0]],
        )
        for key in keys
    ]


def search_catalog(
    db_path: Path, target: str, filters: list[FileFilter],
    limit: FileLimit | None = None,
) -> list[FileInfo]:
    """Records of ``target`` matching at least one filter.

    Each catalog row appears once however many filters accept it, in stored
    order (Global by row; Japan by pack, then position within the pack).

    Args:
        db_path: Catalog database.
        target: Composite target such as ``global-android``.
        filters: Filters to match against file names.
        limit: Optional cap on how many files may be found.

    Raises:
        TooManyFilesError: If the matches exceed ``limit``. With
            ``per_pattern`` it describes the first filter, in the order given,
            that is over. No record is built in that case.
    """
    if not filters:
        return []
    table = get_table_name(target)
    japan = table in JAPAN_TABLE_NAMES
    conn = _connect(db_path)
    try:
        # One read transaction: every statement sees the same catalog, even if
        # a refresh commits meanwhile.
        conn.execute("BEGIN")
        source = f"{table}_bundles" if japan else f"{table}_files"
        names = _find_keys(
            conn, source, "pack_id, position" if japan else "rowid", filters,
            limit, japan,
        )
        keys = sorted(names)
        if japan:
            return _japan_records(conn, target, table, keys, names)
        return _global_records(conn, target, table, keys)
    finally:
        conn.close()


def find_japan_names(db_path: Path, target: str, names: set[str]) -> list[FileInfo]:
    """Japan records whose name is exactly one of ``names``, in stored order.

    Uses the ``filename_lc`` index, then requires the exact spelling.
    """
    # A name holding a lone surrogate can't be in the catalog or be bound.
    lowered = sorted({
        name.lower() for name in names
        if not any("\ud800" <= char <= "\udfff" for char in name)
    })
    if not lowered:
        return []
    table = get_table_name(target)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN")
        hits: dict[tuple, str] = {}
        for chunk in _chunks(lowered, _KEY_CHUNK):
            for pack_id, position, filename in conn.execute(
                f"SELECT pack_id, position, filename FROM {table}_bundles "
                f"WHERE filename_lc IN ({','.join('?' * len(chunk))})",
                chunk,
            ):
                if filename in names:
                    hits[pack_id, position] = filename
        return _japan_records(conn, target, table, sorted(hits), hits)
    finally:
        conn.close()
