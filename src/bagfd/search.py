"""Catalog search: SQLite narrows the candidates, `FileFilter` decides.

The SQL condition built for a filter only has to keep every name the filter
could accept; it may keep more. Whether a name matches is always answered by
`FileFilter`, so matching behaves the same however the candidates were found.
A search reads inside one read transaction and builds records only for hits.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from .database import JAPAN_TABLE_NAMES, _connect, get_table_name
from .enums import FilterMethod
from .filter import AnyFilter, FileFilter
from .models import FileInfo, PackInfo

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


def _find_keys(conn: sqlite3.Connection, source: str, key_columns: str,
               filters: list[FileFilter]) -> dict[tuple, str]:
    """``{row key: filename}`` of every row in ``source`` any filter accepts."""
    judge = AnyFilter(filters)
    width = len(key_columns.split(","))
    hits: dict[tuple, str] = {}
    for where, params in _conditions(filters):
        # Iterate the cursor: candidates are never collected into a list.
        for row in conn.execute(f"SELECT {key_columns}, filename FROM {source}{where}", params):
            key = row[:width]
            if key not in hits and judge.matches(row[width]):
                hits[key] = row[width]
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


def search_catalog(db_path: Path, target: str, filters: list[FileFilter]) -> list[FileInfo]:
    """Records of ``target`` matching at least one filter.

    Each catalog row appears once however many filters accept it, in stored
    order (Global by row; Japan by pack, then position within the pack).

    Args:
        db_path: Catalog database.
        target: Composite target such as ``global-android``.
        filters: Filters to match against file names.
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
        names = _find_keys(conn, source, "pack_id, position" if japan else "rowid", filters)
        keys = sorted(names)
        if japan:
            return _japan_records(conn, target, table, keys, names)
        return _global_records(conn, target, table, keys)
    finally:
        conn.close()
